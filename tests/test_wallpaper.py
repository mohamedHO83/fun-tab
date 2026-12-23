"""The wallpaper behind Orbit: laid out like Windows does, and only when it fits."""

from __future__ import annotations

import pytest
from PIL import Image

from fun_tab import overlay as overlay_mod
from fun_tab import wallpaper as wp
from fun_tab.config import Config
from fun_tab.overlay import Overlay

LEFT, RIGHT = (-100, 0, 0, 50), (0, 0, 100, 50)


@pytest.fixture
def picture(tmp_path):
    """Left half red, right half blue."""
    img = Image.new("RGB", (400, 100), (255, 0, 0))
    img.paste((0, 0, 255), (200, 0, 400, 100))
    path = tmp_path / "w.png"
    img.save(path)
    return str(path)


def _source(path, position):
    return wp.Source(path, 1.0, position, (0, 255, 0), (-100, 0, 100, 50))


def test_a_spanned_picture_is_split_between_the_monitors(picture):
    source = _source(picture, wp.SPAN)
    assert wp.render(source, LEFT, (100, 50)).getpixel((50, 25)) == (255, 0, 0)
    assert wp.render(source, RIGHT, (100, 50)).getpixel((50, 25)) == (0, 0, 255)


def test_a_fitted_picture_shows_the_background_colour_around_it(picture):
    out = wp.render(_source(picture, wp.FIT), RIGHT, (100, 50))
    assert out.getpixel((50, 2)) == (0, 255, 0)
    assert out.getpixel((10, 25)) == (255, 0, 0)


@pytest.mark.parametrize("position", [wp.FILL, wp.STRETCH, wp.CENTER, wp.TILE])
def test_other_layouts_cover_the_whole_screen(picture, position):
    out = wp.render(_source(picture, position), RIGHT, (100, 50))
    assert out.size == (100, 50)
    assert all(out.getpixel(p) != (0, 255, 0) for p in ((0, 0), (99, 0), (0, 49), (99, 49)))


def test_an_unreadable_picture_is_not_an_error(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"nope")
    assert wp.render(_source(str(bad), wp.FILL), RIGHT, (100, 50)) is None
    assert wp.render(_source(str(tmp_path / "gone"), wp.FILL), RIGHT, (100, 50)) is None


def _overlay(monkeypatch, source, **overrides):
    monkeypatch.setattr(overlay_mod.w, "enumerate_monitors", lambda: [("one", RIGHT)])
    monkeypatch.setattr(wp, "current", lambda _rect: source)
    o = Overlay(Config(dim_scale=1, **overrides))
    o._load_walls(o.cfg, o._theme_rev)
    return o


def test_the_wallpaper_is_used_only_with_orbit(monkeypatch, picture):
    source = _source(picture, wp.FILL)
    assert _overlay(monkeypatch, source)._wall(RIGHT) is not None
    assert _overlay(monkeypatch, source, orbit=False)._wall(RIGHT) is None
    assert _overlay(monkeypatch, None)._wall(RIGHT) is None


def test_new_settings_retire_the_prepared_wallpaper(monkeypatch, picture):
    o = _overlay(monkeypatch, _source(picture, wp.FILL))
    o.apply_config(Config(dim_scale=1, dim_veil=10))
    assert o._wall(RIGHT) is None
    o._load_walls(o.cfg, o._theme_rev)
    assert o._wall(RIGHT) is not None


def test_a_changed_picture_is_picked_up(monkeypatch, picture):
    o = _overlay(monkeypatch, _source(picture, wp.FILL))
    before = o._wall(RIGHT)
    o._load_walls(o.cfg, o._theme_rev)
    assert o._wall(RIGHT) is before
    monkeypatch.setattr(wp, "current", lambda _r: _source(picture, wp.FILL)._replace(stamp=2.0))
    o._load_walls(o.cfg, o._theme_rev)
    assert o._wall(RIGHT) is not before
