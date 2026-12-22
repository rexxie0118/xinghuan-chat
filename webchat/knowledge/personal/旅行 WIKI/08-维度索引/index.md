# 08-维度索引

Dataview 聚合页，按维度汇总所有条目。

## 按状态

### 已访
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/01-已访足迹"
WHERE file.name != "index"
SORT file.name ASC
```

### 想去
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/02-心愿清单"
WHERE file.name != "index"
SORT file.name ASC
```

## 按维度

### 地理
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/03-地理志"
WHERE file.name != "index"
SORT file.name ASC
```

### 历史
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/04-历史篇"
WHERE file.name != "index"
SORT file.name ASC
```

### 人文
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/05-人文志"
WHERE file.name != "index"
SORT file.name ASC
```

### 攻略
```dataview
TABLE 一句话说明 as "说明"
FROM "旅行 WIKI/06-攻略与路线"
WHERE file.name != "index"
SORT file.name ASC
```
