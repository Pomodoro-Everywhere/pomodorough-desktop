"""The dial paints from the generated shared dial spec, not from local copies."""

import math

import pytest

from pomodorough import dial_scene, dial_spec, railway_palette

# Bump together with a regenerated dial_spec.py; the generator writes this hash.
PINNED_SPEC_SHA256 = "d8531d1a94c98151551bc08762143c4c942cc338a0a711f4a4066c3bc39b1b36"


def test_generated_dial_spec_is_the_pinned_version():
    assert dial_spec.SPEC_SHA256 == PINNED_SPEC_SHA256


@pytest.mark.parametrize(
    ("chrome_name", "brand_name"),
    [
        ("SKY", "BRAND_SKY"), ("PLATFORM", "BRAND_PLATFORM"), ("PLATFORM_DEEP", "BRAND_PLATFORM_DEEP"),
        ("SIGNAL", "BRAND_SIGNAL"), ("SIGNAL_DEEP", "BRAND_SIGNAL_DEEP"), ("TICKET", "BRAND_TICKET"),
        ("PORCELAIN", "BRAND_PORCELAIN"), ("TRACK", "BRAND_TRACK"), ("STEEL", "BRAND_STEEL"),
        ("DANGER", "BRAND_DANGER"),
    ],
)
def test_window_chrome_uses_the_spec_brand_palette(chrome_name, brand_name):
    assert getattr(railway_palette, chrome_name) == getattr(dial_spec, brand_name)


@pytest.mark.parametrize(
    ("phase_id", "theme"),
    [
        ("focus", dial_spec.FOCUS), ("short_break", dial_spec.SHORT_BREAK),
        ("long_break", dial_spec.LONG_BREAK), ("unknown", dial_spec.FOCUS),
    ],
)
def test_each_phase_paints_its_spec_theme(phase_id, theme):
    assert dial_scene.theme_for(phase_id) is theme


def test_spec_path_rejects_a_verb_it_cannot_draw():
    with pytest.raises(ValueError, match="A"):
        dial_scene.spec_path([("M", (0, 0)), ("A", (5, 5))])


def test_spec_cloud_paths_close_inside_the_dial_square():
    for segments in (dial_spec.CLOUDS_WEST, dial_spec.CLOUDS_EAST):
        path = dial_scene.spec_path(segments)
        assert path.elementCount() > 1
        bounds = path.boundingRect()
        assert 0 <= bounds.left() and bounds.right() <= 100
        assert 0 <= bounds.top() and bounds.bottom() <= 100


def test_light_rides_the_spec_orbit_and_sets_at_the_spec_edge():
    x, y, opacity = dial_scene.sky_orbit(0.0, 1.0, departing=True)
    assert (x, y, opacity) == pytest.approx(
        (dial_spec.ORBIT_CENTER_X, dial_spec.ORBIT_CENTER_Y - dial_spec.ORBIT_TOP_RISE, 1.0)
    )
    x, y, opacity = dial_scene.sky_orbit(0.0, 1 - dial_spec.ORBIT_SET_SHARE, departing=True)
    edge = math.radians(dial_spec.ORBIT_SET_DEGREES)
    assert x - dial_spec.ORBIT_CENTER_X == pytest.approx(dial_spec.ORBIT_TOP_RISE * math.sin(edge))
    assert opacity == pytest.approx(0.0)
