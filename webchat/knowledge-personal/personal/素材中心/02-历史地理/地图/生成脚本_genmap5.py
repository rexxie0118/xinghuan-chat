# -*- coding: utf-8 -*-
import math, sys
sys.path.insert(0, '/tmp')
from mapdata5 import *

CELL = 4.4; OX = 25; OY = 112
LON0, LON1 = 70.0, 141.5
LAT0, LAT1 = 17.5, 54.5
STEP = 0.5
COLS = int(round((LON1-LON0)/STEP)); ROWS = int(round((LAT1-LAT0)/STEP))

def cell_lon(x): return LON0 + (x+0.5)*STEP
def cell_lat(y): return LAT1 - (y+0.5)*STEP
def lonlat_to_xy(lon, lat): return int((lon-LON0)/STEP), int((LAT1-lat)/STEP)
def lonlat_to_px(lon, lat): return OX + (lon-LON0)/STEP*CELL, OY + (LAT1-lat)/STEP*CELL

def pip(px, py, poly):
    inside = False; j = len(poly)-1
    for i in range(len(poly)):
        xi, yi = poly[i]; xj, yj = poly[j]
        if (yi > py) != (yj > py) and px < (xj-xi)*(py-yi)/(yj-yi)+xi:
            inside = not inside
        j = i
    return inside

def raster(poly):
    s = set()
    for y in range(ROWS):
        for x in range(COLS):
            if pip(cell_lon(x), cell_lat(y), poly): s.add((x,y))
    return s

def rline(pts, step=0.06):
    s = set()
    for i in range(len(pts)-1):
        (x0,y0),(x1,y1) = pts[i], pts[i+1]
        d = math.hypot(x1-x0, y1-y0); n = max(2, int(d/step))
        for k in range(n+1):
            t = k/n
            x, y = lonlat_to_xy(x0+(x1-x0)*t, y0+(y1-y0)*t)
            if 0 <= x < COLS and 0 <= y < ROWS: s.add((x,y))
    return s

def runs(cells):
    out = []
    for y in sorted({c[1] for c in cells}):
        xs = sorted({c[0] for c in cells if c[1]==y})
        s = e = xs[0]
        for x in xs[1:]:
            if x == e+1: e = x
            else: out.append((s,e,y)); s = e = x
        out.append((s,e,y))
    return out

def group(cells, attrs, o):
    rs = runs(cells)
    if not rs: return
    o.append('<g %s>' % attrs)
    for a,b,y in rs:
        o.append('<rect x="%g" y="%g" width="%g" height="%g"/>' % (OX+a*CELL, OY+y*CELL, (b-a+1)*CELL, CELL))
    o.append('</g>')

def centroid(cells):
    if not cells: return None
    xs = sum(c[0] for c in cells)/len(cells); ys = sum(c[1] for c in cells)/len(cells)
    return cell_lon(xs), cell_lat(ys)

# ---------- 山脉（单色） ----------
MOUNTAINS = [
 [(76,42),(80,43),(84,43.6),(88,43.5),(91,43.3)],            # 天山
 [(85.5,47),(87.5,48.3),(90.3,48.2)],                        # 阿尔泰
 [(78,36.3),(84,36),(90,36.2),(95,36.5)],                    # 昆仑
 [(94,39),(98,38.4),(102,37.2)],                             # 祁连
 [(80,29.6),(86,28.9),(92,28.4),(95.5,28.4)],                # 喜马拉雅
 [(98.5,31),(100,28),(100.5,26)],                            # 横断
 [(105.7,37.5),(106,38.5),(106.3,39.3)],                     # 贺兰山
 [(106.5,41.3),(111,41.3)],                                  # 阴山
 [(118,46.5),(121,48.5),(123.5,51)],                         # 大兴安岭
 [(113.3,35),(114,37),(114.6,39)],                           # 太行
 [(111.5,35.8),(111.7,37),(112,38.8)],                       # 吕梁
 [(104.5,33.8),(108,34),(110.5,33.6),(111.5,33.3)],          # 秦岭
 [(107.5,25),(110,24.8),(113,24.9)],                         # 南岭
 [(117.2,25.8),(117.6,27.5),(118,28.8)],                     # 武夷
 [(126.5,41.5),(128,42.5),(129.3,43.5)],                     # 长白
 [(113.8,40.9),(116.5,41.4),(119,41.5)],                     # 燕山
]
MOUNT_NAMES = ["天山","阿尔泰","昆仑","祁连","喜马拉雅","横断","贺兰山","阴山",
               "大兴安岭","太行","吕梁","秦岭","南岭","武夷","长白","燕山"]

# ---------- 河流（单色） ----------
RIVERS = [
 ("黄河",[(96.5,35),(99.5,35.3),(102.5,36),(104.5,36.5),(106,39),(106.5,40.7),
          (108.5,41),(110.8,40.3),(110.5,37.5),(110.3,35),(112,34.8),(114.5,34.9),
          (116.5,35.5),(118,36.5),(119.3,37.6)]),
 ("长江",[(91,33.5),(95,33),(97.5,31.5),(99,28.5),(100.5,26.5),(102.5,27),
          (104.5,28.5),(106.5,29.5),(109,30.5),(112,30.6),(114.5,30.5),
          (117,31),(119,31.7),(121.6,31.6)]),
 ("珠江",[(102,25.2),(104.5,24.8),(106.8,24.4),(108.5,24.2),(110.5,23.4),
          (112.5,23.2),(113.5,22.6)]),
 ("黑龙江",[(121.5,53.3),(124,52.5),(126.5,51),(128.5,49.8),(130.5,48.8),
            (133,48.1),(134.8,47.6)]),
 ("雅鲁藏布",[(85,29),(88,29.3),(91,29.5),(94.5,29.2)]),
 ("淮河",[(112,32.2),(114.5,31.8),(117,31.7),(119,31.2)]),
]

# ---------- 栅格化 ----------
land = raster(CN)
island = raster(HAINAN) | raster(TAIWAN)
mainland = land - island
mongolia = raster(MN)

plate_cells = {}
for name, poly in PLATE_POLYS.items():
    plate_cells[name] = raster(poly) & mainland - mongolia

# 逐格唯一归属（先到先得，避免重叠），剩余格子并入“其他”底色
assigned = set()
for name in PLATE_POLYS:
    plate_cells[name] -= assigned
    assigned |= plate_cells[name]
leftover = mainland - mongolia - assigned

# 域外
ext_cells = {name: raster(poly) for name, poly in EXTERNAL_POLYS.items()}
ext_cells["蒙古高原"] -= assigned | leftover  # 与境内防重叠
for name in ["唐努乌梁海","贝加尔","七河","大宛","外东北","朝鲜半岛","越南北部"]:
    for other, cs in ext_cells.items():
        if other != name and other != "蒙古高原":
            ext_cells[name] -= ext_cells[other]
    ext_cells[name] -= ext_cells["蒙古高原"]

# ---------- 边界格：只画“板块与板块相邻”的界线，海岸/国界不画 ----------
owner = {}
for name, cs in plate_cells.items():
    for c in cs: owner[c] = name
for c in leftover: owner[c] = "__left__"

def inter_edge(cells):
    e = set()
    for (x,y) in cells:
        for dx,dy in ((1,0),(-1,0),(0,1),(0,-1)):
            n = (x+dx, y+dy)
            o2 = owner.get(n)
            if o2 is not None and o2 != owner.get((x,y)):
                e.add((x,y)); break
    return e

plate_edge = {name: inter_edge(cs) for name, cs in plate_cells.items()}

# 蒙古与境内板块接壤的边界
m_owner = dict(owner)
for c in ext_cells["蒙古高原"]: m_owner[c] = "蒙古高原"
mongolia_edge = set()
for (x,y) in ext_cells["蒙古高原"]:
    for dx,dy in ((1,0),(-1,0),(0,1),(0,-1)):
        o2 = m_owner.get((x+dx, y+dy))
        if o2 is not None and o2 != "蒙古高原":
            mongolia_edge.add((x,y)); break

ext_edge = {name: inter_edge(cs) for name, cs in ext_cells.items() if name != "蒙古高原"}

# ---------- SVG ----------
FILL   = "#A5DCC8"; EDGE = "#4CA380"
MFILL  = "#D9EDDC"; MEDGE = "#2F8A6B"
EFILL  = "#FAECE7"; EEDGE = "#F0B27A"
BASE   = "#EFEDE4"; ISL  = "#D8DCD4"
MCOL   = "#6E3A14"   # 山脉单色
RCOL   = "#1B6FB8"   # 河流单色

o = []
W = OX + COLS*CELL + 15
o.append('<svg viewBox="0 0 %g 520" width="%g" height="520" role="img" xmlns="http://www.w3.org/2000/svg">' % (W, W))
o.append('<title>中国历史地缘板块像素图（拼合版）</title>')
o.append('<text x="30" y="22" font-size="14" font-weight="500" fill="#2C2C2A">中国历史地缘板块 · 像素地图（板块无缝拼合 · 域外按接壤轮廓）</text>')
lx = 30
for fill, edge, txt in [(FILL,EDGE,"境内 18 板块"),(MFILL,MEDGE,"蒙古高原（域外）"),(EFILL,EEDGE,"外延方向（域外）")]:
    o.append('<rect x="%d" y="32" width="12" height="12" fill="%s" stroke="%s" stroke-width="0.6"/>' % (lx, fill, edge))
    o.append('<text x="%d" y="42" font-size="10.5" fill="#444441">%s</text>' % (lx+15, txt))
    lx += 15 + 10.5*len(txt) + 22
o.append('<rect x="%d" y="32" width="12" height="12" fill="%s"/>' % (lx, MCOL))
o.append('<text x="%d" y="42" font-size="10.5" fill="#444441">山脉（单色）</text>' % (lx+15, )); lx += 15 + 10.5*9 + 22
o.append('<rect x="%d" y="32" width="12" height="12" fill="%s"/>' % (lx, RCOL))
o.append('<text x="%d" y="42" font-size="10.5" fill="#444441">河流（单色）</text>' % (lx+15, )); lx += 15 + 10.5*9 + 22
o.append('<rect x="%d" y="32" width="12" height="12" fill="%s" stroke="#B4B2A9" stroke-width="0.5"/>' % (lx, ISL))
o.append('<text x="%d" y="42" font-size="10.5" fill="#5F5E5A">海岛</text>' % (lx+15,))

# 底色陆地
group(mainland - island - mongolia - assigned, 'fill="%s"' % FILL, o)  # leftover 用板块底色防缝隙
group(island, 'fill="%s" stroke="#B4B2A9" stroke-width="0.4"' % ISL, o)
# 境内板块：先底色后边界
for name, cs in plate_cells.items():
    group(cs, 'fill="%s"' % FILL, o)
for name, cs in plate_edge.items():
    group(cs, 'fill="%s"' % EDGE, o)
# 域外
group(ext_cells["蒙古高原"], 'fill="%s"' % MFILL, o)
group(mongolia_edge, 'fill="%s"' % MEDGE, o)
for name in ["唐努乌梁海","贝加尔","七河","大宛","外东北","朝鲜半岛","越南北部"]:
    group(ext_cells[name], 'fill="%s"' % EFILL, o)
    group(ext_edge[name], 'fill="%s"' % EEDGE, o)
# 山脉 / 河流
mcells = set()
for pts in MOUNTAINS: mcells |= rline(pts)
group(mcells, 'fill="%s"' % MCOL, o)
rcells = set()
for _, pts in RIVERS: rcells |= rline(pts)
group(rcells, 'fill="%s"' % RCOL, o)

# ---------- 标签：以板块质心为基准，必要时手动微调 ----------
LABELS = {
 "西域":(85,41.5),"河西走廊":(99.5,39.8),"青海":(96,34.8),"河套":(108.3,40.6),
 "陕西":(108,35.2),"山西":(112.3,37.4),"河北":(116.8,38.6),"中原":(114.5,33.5),
 "山东":(119,36.2),"江东江南":(120.5,29.8),"闽":(118.3,26.3),"荆楚":(112,28.8),
 "巴蜀":(105,30.8),"西藏":(87,31.5),"云贵":(103.5,24.5),"岭南":(111,23),
 "东北":(125,45.5),"蒙古高原":(104,46.5),"唐努乌梁海":(92.5,51.3),"贝加尔":(108,51.6),
 "七河":(80,45),"大宛":(73.5,41),"外东北":(132.5,47.5),"朝鲜半岛":(127.8,37.5),
 "越南北部":(106,19.5),"琼":(109.7,19.1),"台":(121,23.3),
}
print("CENTROIDS:", file=sys.stderr)
for name, cs in plate_cells.items():
    c = centroid(cs)
    if c: print("  %s: (%.1f, %.1f)  manual: %s" % (name, c[0], c[1], LABELS.get(name)), file=sys.stderr)
for name, cs in ext_cells.items():
    c = centroid(cs)
    if c: print("  [ext] %s: (%.1f, %.1f)  manual: %s" % (name, c[0], c[1], LABELS.get(name)), file=sys.stderr)
for name,(lon,lat) in LABELS.items():
    x, y = lonlat_to_px(lon, lat)
    color = "#085041" if name in PLATE_POLYS else ("#993C1D" if name != "琼" and name != "台" else "#5F5E5A")
    o.append('<text x="%.0f" y="%.0f" text-anchor="middle" dominant-baseline="central" font-size="8" font-weight="500" fill="%s" stroke="#F7F5EE" stroke-width="2" paint-order="stroke" stroke-linejoin="round">%s</text>' % (x, y, color, name))

o.append('<text x="30" y="%d" font-size="9.5" fill="#5F5E5A">境内板块共用边界顶点无缝拼合 · 域外按实际接壤绘制轮廓 · 山脉/河流各单色 · 走向示意 · 非精确疆域</text>' % (OY + ROWS*CELL + 20))
o.append('</svg>')
print("\n".join(o))
