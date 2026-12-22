#!/usr/bin/env python3
"""Generate accurate country outline images with flag fills using Natural Earth data via cartopy."""

import os
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.path import Path
from matplotlib.patches import PathPatch
import numpy as np
import cartopy.io.shapereader as shpreader
from shapely.geometry import MultiPolygon, Polygon, box

OUTPUT_DIR = os.path.join(os.path.dirname(__file__), 'images')

COUNTRIES = {
    'jp': {
        'name': '日本',
        'ne_name': 'Japan',
        'flag_type': 'circle',
        # Bounding box for main Japanese islands only (exclude distant islands)
        'main_bbox': (128, 30, 146, 46),
    },
    'fr': {
        'name': '法国',
        'ne_name': 'France',
        'flag_type': 'vertical',
        # Bounding box for metropolitan France only
        'main_bbox': (-5, 41, 10, 51.5),
    },
    'pl': {
        'name': '波兰',
        'ne_name': 'Poland',
        'flag_type': 'horizontal',
        'main_bbox': None,  # Poland has no overseas territories
    },
}


def get_country_geometry(ne_name, main_bbox=None):
    """Get country geometry, optionally clipped to main territory bbox."""
    reader = shpreader.natural_earth(resolution='50m', category='cultural',
                                      name='admin_0_countries')
    for record in shpreader.Reader(reader).records():
        if record.attributes['NAME'] == ne_name:
            geom = record.geometry
            if main_bbox:
                bbox = box(*main_bbox)
                geom = geom.intersection(bbox)
                if geom.is_empty:
                    return record.geometry
            return geom
    return None


def get_bounds(geometry, padding_factor=0.12):
    minx, miny, maxx, maxy = geometry.bounds
    dx = maxx - minx
    dy = maxy - miny
    pad = max(dx, dy) * padding_factor
    return minx - pad, maxx + pad, miny - pad, maxy + pad


def geometry_to_paths(geometry):
    paths = []
    if isinstance(geometry, MultiPolygon):
        polys = list(geometry.geoms)
    elif isinstance(geometry, Polygon):
        polys = [geometry]
    else:
        return paths
    for poly in polys:
        if poly.area < 0.1:
            continue
        coords = list(poly.exterior.coords)
        verts = [(x, y) for x, y in coords]
        codes = [Path.MOVETO] + [Path.LINETO] * (len(verts) - 2) + [Path.CLOSEPOLY]
        paths.append(Path(verts, codes))
        for interior in poly.interiors:
            coords = list(interior.coords)
            verts = [(x, y) for x, y in coords]
            codes = [Path.MOVETO] + [Path.LINETO] * (len(verts) - 2) + [Path.CLOSEPOLY]
            paths.append(Path(verts, codes))
    return paths


def make_flag_image(flag_type, width, height):
    img = np.zeros((height, width, 3), dtype=np.uint8)
    if flag_type == 'vertical':
        colors = [(0x00, 0x23, 0x95), (0xFF, 0xFF, 0xFF), (0xED, 0x29, 0x39)]
        third = width // 3
        img[:, :third] = colors[0]
        img[:, third:2*third] = colors[1]
        img[:, 2*third:] = colors[2]
    elif flag_type == 'horizontal':
        colors = [(0xFF, 0xFF, 0xFF), (0xDC, 0x14, 0x3C)]
        half = height // 2
        img[:half] = colors[0]
        img[half:] = colors[1]
    elif flag_type == 'circle':
        img[:] = (0xFF, 0xFF, 0xFF)
        cx, cy = width // 2, height // 2
        r = int(min(width, height) * 0.42)
        yy, xx = np.ogrid[:height, :width]
        mask = (xx - cx)**2 + (yy - cy)**2 <= r**2
        img[mask] = (0xBC, 0x00, 0x2D)
    return img


def generate_image(code, info, size=500, dpi=120, draw_border=True):
    geometry = get_country_geometry(info['ne_name'], info.get('main_bbox'))
    if geometry is None:
        print(f"  WARNING: Could not find geometry for {info['ne_name']}")
        return

    minx, maxx, miny, maxy = get_bounds(geometry)

    fig_w = size / dpi
    fig_h = size / dpi
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)
    ax.set_aspect('equal')
    ax.axis('off')
    ax.set_facecolor('white')

    paths = geometry_to_paths(geometry)
    if not paths:
        plt.close()
        return

    compound = Path.make_compound_path(*paths)

    flag_img = make_flag_image(info['flag_type'], size * 3, size * 3)

    flag_extent = [minx, maxx, miny, maxy]
    img_artist = ax.imshow(flag_img, extent=flag_extent, aspect='auto', zorder=1,
                           origin='upper', interpolation='bilinear')

    clip_patch = PathPatch(compound, transform=ax.transData)
    img_artist.set_clip_path(clip_patch)

    if draw_border:
        for path in paths:
            verts = path.vertices
            ax.plot(verts[:, 0], verts[:, 1], color='#222222', linewidth=1.0, zorder=3)

    plt.tight_layout(pad=0)
    plt.subplots_adjust(left=0, right=1, top=1, bottom=0)

    suffix = 'accurate' if draw_border else 'silhouette'
    filepath = os.path.join(OUTPUT_DIR, f'{code}-{suffix}.png')
    plt.savefig(filepath, dpi=dpi, transparent=False, bbox_inches='tight', pad_inches=0)
    plt.close()
    print(f"  -> {filepath}")


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print("Generating country outline images with Natural Earth data...")

    for code, info in COUNTRIES.items():
        print(f"\n{info['name']} ({code}):")
        generate_image(code, info, draw_border=True)
        generate_image(code, info, draw_border=False)

    print(f"\nDone! Images saved to: {OUTPUT_DIR}")


if __name__ == '__main__':
    main()
