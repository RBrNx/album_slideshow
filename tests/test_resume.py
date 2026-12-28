"""Long slide intervals, and picking up the same slide after a restart."""
from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from custom_components import album_slideshow as integration
from custom_components.album_slideshow import camera, coordinator
from custom_components.album_slideshow import store as store_module
from custom_components.album_slideshow.const import ORDER_ALBUM, ORDER_RANDOM
from custom_components.album_slideshow.number import SlideIntervalNumber
from custom_components.album_slideshow.store import SlideshowStore
from tests.test_camera_next_slide import _FakeHass

NOW = 1_800_000_000.0
POSITION = "album_slideshow.test.position"


class _Storage:
    def __init__(self, data=None):
        self.data = data
        self.pending = None
        self.saved = []
        self.removed = False

    async def async_load(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data

    def async_delay_save(self, data_func, delay):
        self.pending = (data_func, delay)

    def write_pending(self):
        """Home Assistant's delayed write."""
        data_func, _delay = self.pending
        self.pending = None
        self.saved.append(data_func())

    async def async_save(self, data):
        self.pending = None
        self.saved.append(data)

    async def async_remove(self):
        self.removed = True


@pytest.fixture
def files(monkeypatch):
    stored: dict[str, _Storage] = {}
    monkeypatch.setattr(store_module, "Store", lambda hass, version, key: stored.setdefault(key, _Storage()))
    return stored


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(camera, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(camera.ip, "resolve_output_size", lambda *args: (80, 40))
    return clock


def _photo(n: int, *, portrait: bool = False) -> coordinator.MediaItem:
    width, height = (40, 80) if portrait else (80, 40)
    return coordinator.MediaItem(
        url=f"https://example.test/{n}.jpg", width=width, height=height,
        mime_type="image/jpeg", filename=f"{n}.jpg", source_id=f"photo-{n}",
    )


async def _store(files, saved=None, **settings) -> SlideshowStore:
    files[POSITION] = _Storage(saved)
    store = SlideshowStore(**settings)
    await store.async_load_position(object(), "test")
    return store


def _camera(items, store) -> camera.AlbumSlideshowCamera:
    coord = SimpleNamespace(data={"items": items}, async_add_listener=lambda listener: None)
    cam = camera.AlbumSlideshowCamera(_FakeHass(), SimpleNamespace(entry_id="test", title="Test"), coord, store)
    cam.async_write_ha_state = lambda: None
    cam._schedule_preload = lambda: None
    for item in items:
        with Image.new("RGB", (item.width, item.height), (90, 70, 120)) as image:
            output = BytesIO()
            image.save(output, format="JPEG")
            cam._download_cache.put(item.url, output.getvalue())
    return cam


def _pending(files) -> dict:
    """What would be written now, without writing it."""
    data_func, delay = files[POSITION].pending
    assert delay == store_module._POSITION_SAVE_DELAY
    return data_func.__self__._position_data()


def test_slide_interval_goes_up_to_a_day():
    assert SlideIntervalNumber._attr_native_max_value == 86400


@pytest.mark.parametrize("saved", [
    None,
    [],
    {"photo_ids": [], "shown_at": NOW},
    {"photo_ids": ["a", "b", "c"], "shown_at": NOW},
    {"photo_ids": [""], "shown_at": NOW},
    {"photo_ids": [7], "shown_at": NOW},
    {"photo_ids": "a", "shown_at": NOW},
    {"photo_ids": ["a"]},
    {"photo_ids": ["a"], "shown_at": True},
    {"photo_ids": ["a"], "shown_at": "1800000000"},
    {"photo_ids": ["a"], "shown_at": float("nan")},
    {"photo_ids": ["a"], "shown_at": float("inf")},
    OSError("unreadable"),
])
def test_a_missing_or_damaged_saved_slide_is_ignored(files, saved):
    store = asyncio.run(_store(files, saved))
    assert store.resume_point is None


def test_a_saved_slide_is_loaded(files):
    store = asyncio.run(_store(files, {"photo_ids": ["a", "b"], "shown_at": 1800000000}))
    assert store.resume_point == {"photo_ids": ["a", "b"], "shown_at": NOW}


def test_saving_waits_and_a_reload_writes_it_right_away(files):
    async def run():
        store = await _store(files)
        store.save_position(["a", "b"], NOW)
        assert _pending(files) == {"photo_ids": ["a", "b"], "shown_at": NOW}
        assert files[POSITION].saved == []
        await store.async_flush_position()
        assert files[POSITION].saved == [{"photo_ids": ["a", "b"], "shown_at": NOW}]
        await store.async_flush_position()
        assert len(files[POSITION].saved) == 1

    asyncio.run(run())


def test_later_slides_join_the_waiting_write_instead_of_pushing_it_back(files):
    async def run():
        store = await _store(files)
        store.save_position(["a"], NOW)
        waiting = files[POSITION].pending
        store.save_position(["b"], NOW + 60)
        assert files[POSITION].pending is waiting
        assert _pending(files) == {"photo_ids": ["b"], "shown_at": NOW + 60}
        files[POSITION].write_pending()
        assert files[POSITION].saved == [{"photo_ids": ["b"], "shown_at": NOW + 60}]
        # The next slide schedules another write.
        store.save_position(["c"], NOW + 120)
        assert _pending(files) == {"photo_ids": ["c"], "shown_at": NOW + 120}

    asyncio.run(run())


def test_the_cycle_is_only_listed_when_it_is_written(files):
    async def run():
        store = await _store(files)
        listed = []
        for n in range(3):
            store.save_position(["a"], NOW, lambda n=n: listed.append(n) or {"shown": [str(n)], "held": []})
        assert listed == []
        files[POSITION].write_pending()
        assert files[POSITION].saved[-1]["cycle"]["shown"] == ["2"]
        assert listed == [2]

    asyncio.run(run())


def test_a_slide_without_photo_ids_is_not_resumed(files):
    async def run():
        store = await _store(files)
        store.save_position(["a", None], NOW)
        assert _pending(files) == {"photo_ids": ["a"], "shown_at": NOW}
        store.save_position([None, "b"], NOW)
        assert _pending(files) == {}

    asyncio.run(run())


def test_removing_an_album_deletes_its_saved_files(files):
    asyncio.run(integration.async_remove_entry(object(), SimpleNamespace(entry_id="test")))
    assert files["album_slideshow.test.hidden"].removed
    assert files[POSITION].removed


def test_a_restart_resumes_the_slide_with_the_time_it_had_left(files):
    items = [_photo(n) for n in range(6)]

    async def run():
        saved = {"photo_ids": [items[3].photo_id], "shown_at": NOW - 600}
        cam = _camera(items, await _store(files, saved, order_mode=ORDER_RANDOM, slide_interval=3600))
        await cam._rebuild_current_frame()
        assert cam._current_frame.meta["photo_ids"] == [items[3].photo_id]
        assert cam._remaining_hold() == 3000
        assert _pending(files) == saved

    asyncio.run(run())


@pytest.mark.parametrize(("shown_at", "left"), [(NOW - 7200, 0), (NOW + 600, 3600)])
def test_a_resumed_slide_never_waits_less_than_nothing_or_more_than_the_interval(files, shown_at, left):
    items = [_photo(n) for n in range(3)]

    async def run():
        saved = {"photo_ids": [items[1].photo_id], "shown_at": shown_at}
        cam = _camera(items, await _store(files, saved, slide_interval=3600))
        await cam._rebuild_current_frame()
        assert cam._remaining_hold() == left

    asyncio.run(run())


def test_a_restart_keeps_both_photos_of_a_pair(files):
    items = [_photo(n, portrait=True) for n in range(6)]

    async def run(saved_ids):
        saved = {"photo_ids": saved_ids, "shown_at": NOW}
        cam = _camera(items, await _store(files, saved, order_mode=ORDER_ALBUM, portrait_mode="pair"))
        await cam._rebuild_current_frame()
        return cam._current_frame.meta["photo_ids"]

    ids = [item.photo_id for item in items]
    # Without a saved partner, the nearest one would be picked.
    assert asyncio.run(run([ids[2]])) == [ids[2], ids[3]]
    assert asyncio.run(run([ids[2], ids[4]])) == [ids[2], ids[4]]


def test_without_a_saved_slide_random_order_starts_on_a_random_photo(files):
    items = [_photo(n) for n in range(6)]

    async def run():
        cam = _camera(items, await _store(files, order_mode=ORDER_RANDOM))
        await cam._rebuild_current_frame()
        return cam._current_frame.meta["photo_ids"][0]

    first = {asyncio.run(run()) for _ in range(10)}
    assert items[0].photo_id not in first


@pytest.mark.parametrize("saved_id", [None, "photo-gone"])
def test_ordered_modes_start_at_the_beginning_without_a_saved_slide(files, saved_id):
    items = [_photo(n) for n in range(4)]

    async def run():
        saved = {"photo_ids": [saved_id], "shown_at": NOW - 60} if saved_id else None
        cam = _camera(items, await _store(files, saved, order_mode=ORDER_ALBUM))
        await cam._rebuild_current_frame()
        assert cam._current_frame.meta["photo_ids"] == [items[0].photo_id]
        assert cam._resume_anchor is None

    asyncio.run(run())


def test_each_new_slide_is_saved_but_a_rerender_keeps_its_time(files, _clock):
    items = [_photo(n) for n in range(4)]

    async def run():
        cam = _camera(items, await _store(files, order_mode=ORDER_ALBUM))
        await cam._rebuild_current_frame()
        assert _pending(files) == {"photo_ids": [items[0].photo_id], "shown_at": NOW}
        _clock.now = NOW + 30
        await cam._rebuild_current_frame()
        assert _pending(files) == {"photo_ids": [items[0].photo_id], "shown_at": NOW}
        await cam._show_next_frame()
        assert _pending(files) == {"photo_ids": [items[1].photo_id], "shown_at": NOW + 30}
        await cam.async_will_remove_from_hass()
        assert files[POSITION].saved == [{"photo_ids": [items[1].photo_id], "shown_at": NOW + 30}]

    asyncio.run(run())


def test_pausing_gives_a_resumed_slide_a_full_interval(files):
    async def run():
        cam = _camera([_photo(0)], await _store(files, paused=True))
        cam._resume_anchor = NOW - 600
        waiting = asyncio.create_task(cam._wait_or_interrupt(5))
        await asyncio.sleep(0)
        assert cam._resume_anchor is None
        cam._interrupt_event.set()
        assert await waiting is True

    asyncio.run(run())


def test_a_returning_viewer_gives_a_resumed_slide_a_full_interval(files):
    async def run():
        cam = _camera([_photo(0)], await _store(files, pause_when_unwatched=True))
        cam._resume_anchor = NOW - 600
        cam._on_viewers_change()
        assert cam._resume_anchor is None

    asyncio.run(run())


def test_the_first_slide_waits_for_restored_settings(files):
    async def run():
        store = await _store(files)
        store.settings_restored = asyncio.Event()
        cam = _camera([_photo(0)], store)
        seen = []

        async def rebuild():
            seen.append(cam.store.order_mode)
            raise asyncio.CancelledError

        cam._rebuild_current_frame = rebuild
        loop = asyncio.create_task(cam._render_loop())
        await asyncio.sleep(0.01)
        assert seen == []
        store.order_mode = ORDER_ALBUM
        store.settings_restored.set()
        with pytest.raises(asyncio.CancelledError):
            await loop
        assert seen == [ORDER_ALBUM]

    asyncio.run(run())


# ── Carrying on the random-order cycle after a restart ────────────────────


@pytest.mark.parametrize("cycle", [
    "shown",
    {"held": []},
    {"shown": "abc"},
    {"shown": ["a", 7]},
    {"shown": ["a", ""]},
    {"shown": ["a"], "held": None},
])
def test_a_damaged_saved_cycle_is_ignored_but_the_slide_is_kept(files, cycle):
    store = asyncio.run(_store(files, {"photo_ids": ["a"], "shown_at": NOW, "cycle": cycle}))
    assert store.resume_cycle is None
    assert store.resume_point == {"photo_ids": ["a"], "shown_at": NOW}


def test_a_saved_cycle_is_loaded(files):
    store = asyncio.run(_store(files, {"cycle": {"shown": ["a", "b"]}}))
    assert store.resume_cycle == {"shown": ["a", "b"], "held": []}
    assert store.resume_point is None


def test_ordered_modes_save_no_cycle(files):
    items = [_photo(n) for n in range(4)]

    async def run():
        cam = _camera(items, await _store(files, order_mode=ORDER_ALBUM))
        await cam._rebuild_current_frame()
        await cam._show_next_frame()
        assert "cycle" not in _pending(files)

    asyncio.run(run())


async def _shown_after_restarts(files, items, slides_per_run, runs, **settings):
    shown = []
    saved = None
    for _ in range(runs):
        cam = _camera(items, await _store(files, saved, order_mode=ORDER_RANDOM, **settings))
        await cam._rebuild_current_frame()
        if shown:
            # The resumed slide is the one that was up; it isn't shown again.
            assert cam._current_frame.meta["photo_ids"] == [shown[-1]]
        else:
            shown.append(cam._current_frame.meta["photo_ids"][0])
        for _ in range(slides_per_run):
            await cam._show_next_frame()
            shown.append(cam._current_frame.meta["photo_ids"][0])
        await cam.async_will_remove_from_hass()
        saved = files[POSITION].saved[-1]
    return shown, saved


def test_a_restart_carries_on_the_cycle_instead_of_starting_a_new_one(files):
    items = [_photo(n) for n in range(12)]
    for _ in range(5):
        shown, saved = asyncio.run(_shown_after_restarts(files, items, 2, 4))
        # 1 + 4 runs x 2 slides = 9 slides, all different photos.
        assert len(shown) == 9 == len(set(shown))
        assert len(saved["cycle"]["shown"]) == 9


def test_a_saved_cycle_is_short_tokens_not_photo_ids(files):
    items = [_photo(n) for n in range(6)]
    _shown, saved = asyncio.run(_shown_after_restarts(files, items, 1, 1))
    tokens = saved["cycle"]["shown"]
    assert all(len(token) == 16 for token in tokens)
    assert not {item.photo_id for item in items} & set(tokens)


def test_after_a_whole_cycle_a_restart_starts_the_next_one(files):
    items = [_photo(n) for n in range(4)]
    for _ in range(20):
        shown, _saved = asyncio.run(_shown_after_restarts(files, items, 3, 3))
        assert set(shown[:4]) == {item.photo_id for item in items}
        # The next cycle holds the last cycle's second half back for its end.
        assert not set(shown[4:6]) & set(shown[2:4])


def test_photos_held_back_for_the_end_stay_there_after_a_restart(files):
    items = [_photo(n) for n in range(8)]
    for _ in range(10):
        # The first run ends one slide into the second cycle.
        shown, _saved = asyncio.run(_shown_after_restarts(files, items, 8, 2))
        held = set(shown[4:8])
        assert not set(shown[8:12]) & held
        assert set(shown[12:16]) == held


def test_photos_added_while_home_assistant_was_down_join_the_unshown_ones(files):
    items = [_photo(n) for n in range(8)]

    async def run():
        shown, saved = await _shown_after_restarts(files, items, 3, 1)
        # New photos land at the front, so every old photo moves to a new index.
        grown = [_photo(n) for n in range(100, 103)] + items
        cam = _camera(grown, await _store(files, saved, order_mode=ORDER_RANDOM))
        await cam._rebuild_current_frame()
        assert cam._current_frame.meta["photo_ids"] == [shown[-1]]
        later = []
        for _ in range(7):
            await cam._show_next_frame()
            later.append(cam._current_frame.meta["photo_ids"][0])
        assert set(later) == {item.photo_id for item in grown} - set(shown)

    asyncio.run(run())


def test_going_back_does_not_make_shown_photos_unshown(files):
    items = [_photo(n) for n in range(12)]

    async def run():
        cam = _camera(items, await _store(files, order_mode=ORDER_RANDOM, navigation_buffer_size=5))
        await cam._rebuild_current_frame()
        for _ in range(6):
            await cam._show_next_frame()
        for _ in range(4):
            await cam._show_previous_frame()
        saved = _pending(files)
        assert saved["photo_ids"] == cam._current_frame.meta["photo_ids"]
        assert len(saved["cycle"]["shown"]) == 7
        # Going forward over the same slides adds nothing; a new one does.
        for _ in range(4):
            await cam._show_next_frame()
        assert len(_pending(files)["cycle"]["shown"]) == 7
        await cam._show_next_frame()
        assert len(_pending(files)["cycle"]["shown"]) == 8

    asyncio.run(run())


def test_with_the_setting_off_a_restart_shuffles_a_new_cycle(files):
    items = [_photo(n) for n in range(6)]

    async def run():
        _shown, saved = await _shown_after_restarts(files, items, 2, 1)
        assert saved["cycle"]
        store = await _store(files, saved, order_mode=ORDER_RANDOM, resume_shuffle=False)
        cam = _camera(items, store)
        cursor = cam._capture_cursor()
        assert cam._restored_cycle(cursor, items) == cursor
        await cam._rebuild_current_frame()
        # The slide that was up still resumes.
        assert cam._current_frame.meta["photo_ids"] == saved["photo_ids"]
        await cam._show_next_frame()
        assert "cycle" not in _pending(files)
        store.resume_shuffle = True
        await cam._show_next_frame()
        assert "cycle" in _pending(files)

    asyncio.run(run())


def test_photos_gone_from_the_album_are_dropped_from_the_saved_cycle(files):
    items = [_photo(n) for n in range(8)]

    async def run():
        shown, saved = await _shown_after_restarts(files, items, 3, 1)
        remaining = [item for item in items if item.photo_id != shown[0]]
        cam = _camera(remaining, await _store(files, saved, order_mode=ORDER_RANDOM))
        await cam._rebuild_current_frame()
        later = []
        for _ in range(4):
            await cam._show_next_frame()
            later.append(cam._current_frame.meta["photo_ids"][0])
        assert not set(later) & set(shown)
        assert len(set(later)) == 4

    asyncio.run(run())


def test_age_bias_ignores_a_saved_cycle(files):
    items = [_photo(n) for n in range(6)]

    async def run():
        store = await _store(files, {"cycle": {"shown": ["x"]}}, order_mode=ORDER_RANDOM, shuffle_age_bias=50)
        cam = _camera(items, store)
        cursor = cam._capture_cursor()
        assert cam._restored_cycle(cursor, items) == cursor

    asyncio.run(run())
