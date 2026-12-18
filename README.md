# 3Dmigoto/XXMI Model Importer for Blender

Blender add-on that imports 3Dmigoto / XXMI game mod models (`.ini` + `.buf` + `.ib` + `.dds`)
into Blender, with texture auto-classification, auto-assignment and MMD skeleton binding tools.

一款把 3Dmigoto / XXMI 格式游戏 MOD 模型导入 Blender 的插件（附贴图自动分类、自动配对、MMD 骨骼绑骨工具）。

<p>
<img alt="Blender" src="https://img.shields.io/badge/Blender-3.0%2B-orange">
<img alt="Version" src="https://img.shields.io/badge/version-3.26.2-blue">
<img alt="License" src="https://img.shields.io/badge/license-MIT-green">
</p>

## 此项目为 100% AI 项目

## 支持的游戏 / Supported Games

| 游戏 / Game | 格式 / Format | 模型 | 贴图 | 权重 |
|-------------|---------------|------|------|------|
| 原神 / Genshin Impact | XXMI | ✅ | ✅ | ✅ |
| 崩坏：星穹铁道 / Honkai: Star Rail | XXMI | ✅ | ✅ | ✅ |
| 绝区零 / Zenless Zone Zero | ZZMI | ✅ | ✅ | ✅ |
| 鸣潮 / Wuthering Waves | WWMI | ✅ | ✅ | ⚠️ 待优化 |
| 明日方舟：终末地 / Arknights: Endfield | EFMI | ✅ | ✅ | ⚠️ 待优化 |

## 功能 / Features

### 导入
- 直接导入 `.ini`（自动解析 `.buf` / `.ib` / `.dds`），支持 ZIP / RAR / 7z 与文件夹
- 游戏格式自动检测或手动指定；自动缩放（包围盒 → 约 1.7m 人形高度）、手动缩放、旋转/镜像
- 按 draw call 自动拆分部件；「翻转面朝向」默认关闭（WW/EF 法线不对时可手动开启）
- 原神 / 崩铁模型默认自动摆正为 Z 轴向上、脚底落在 XY 平面上，并自动校正左右镜像（其他游戏保持原坐标）
- GIMI 拆分部件按完整资源名配对 Position / Texcoord / Blend，不再把第一个顶点流套给所有部件；缺少显式 `ib` 时使用同名打包 IB

### 贴图
- **路径解析**：跨 INI（`mod.ini` + `img.ini`）、多级子目录、大小写不一致、兄弟目录（`Denia liber/Textures`）
- **全文件夹贴图列表**：INI 引用优先，自动排除 `toggles/` `res_gui/` `buttonui/` 等菜单图
- **功能分类**：`DIFF` `NORM` `LIGHT` `MASK` `FX` `ALPHA` `OUTLINE` `AO`，支持按类型过滤
  - 依据：INI 资源名 > 文件名 > 所在目录 > DDS 头/像素统计（纯 hash 命名贴图也能认）
- **自动配对**：基础色只认基础色、法线进 Normal Map、光照进 Specular、特效进 Emission；同部件多贴图自动筛选；支持“兄弟贴图推导”（`XxxDiffuse.dds` → `XxxLightMap.dds`）
- **原生 DDS 加载**：图像直接指向 MOD 里的 `.dds`；Alpha 全 0 的贴图自动按不透明显示（不再“整片透明”）
- 贴图管理面板、贴图变体切换、一键导出（DDS → PNG）

### 骨骼 / 权重
- 读取 Blend 缓冲：原神/星铁/绝区零 float32、鸣潮 R8×8、终末地 uint16，并做**权重归一化**
- GIMI float32 权重保留有效的根骨骼 0 号，按整组连续槽位识别骨骼偏移，避免权重错位
- **PMX 骨架加载**：直接读 PMX，按整个 MOD 包围盒自动缩放与脚底对齐（Y-up / Z-up 自动判断）
- **点选绑定**：选中骨架里的一根骨骼 → 点顶点组右侧 🔗 → 权重合并并改名成骨骼名（多对一自动相加）
- 从 MMD tools 已导入的模型提取骨架

### UV
- `auto` 模式**按每个贴图缓冲区独立判定**格式与偏移（half-float / uint16 / float32 / 非连续 uint16）
- 用**网格面积相关性 + 顶点序列双尺子**裁决，支持同一 MOD 内混合编码
- 读取失败/全零时自动换用 `_Texcoord_LOD1` 等同部件备用流

### 其他
- 游戏开关面板（解析 INI `global persist` 变量，直接切换服饰/配件）
- 多 MOD 隔离、网格变体分组（显示/隐藏/高亮描边）
- 中英双语界面

## 安装 / Installation

1. 下载 [`io_import_3dmigoto.py`](io_import_3dmigoto.py)
2. Blender → Edit → Preferences → Add-ons → **Install from Disk** → 选这个 `.py`
3. 勾选启用 `3Dmigoto/XXMI Model Importer`

> ⚠️ 只装 `io_import_3dmigoto.py`。不要选 `.bak` / `.py.original` 之类备份文件，否则会报 `No module named 'io_import_3dmigoto.xxx'`。

### 可选：Pillow（DDS 转换兜底）

Blender → Scripting → 新建脚本 → 运行：

```python
import subprocess, sys
subprocess.call([sys.executable, '-m', 'pip', 'install', 'Pillow'])
```

## 使用 / Usage

```
File → Import → 3Dmigoto 模型 / 3Dmigoto Model (.ini)
```

### 导入选项

| 选项 | 说明 | 默认 |
|------|------|------|
| 游戏 / Game | 影响 UV 解析与缩放 | 自动检测 |
| 镜像 X/Y/Z | 翻转模型 | 关 |
| 翻转面朝向 | 反转面绕序（修复 WW/EF 法线） | 关 |
| X/Y/Z 旋转 | 手动附加旋转角度 | 0° |
| 缩放比例 / 自动缩放 | 手动倍数 / 按包围盒估算 | 1.0 / 关 |
| 分离部件 | 每个 draw call 独立对象 | 开 |
| 启用特殊贴图 | 按分类挂载 Normal/Light/Mask/FX | 开 |
| UV 格式 | auto 逐缓冲区自动判定 | 自动检测 |

### 绑 MMD 骨架（推荐流程）

1. 导入 MOD；用 MMD tools 导入 PMX 骨架，选中骨架后在侧栏「骨骼管理」→ **📥 提取MMD骨架**
2. 保持骨架选中，再选中网格进入 **权重绘制模式**；在「顶点组」列表里点一个顶点组名称，该组会高亮并显示权重
3. 在权重绘制模式下选骨骼：骨架保持 **姿态模式**，3D 视图标题栏切到 **骨骼选择**（快捷键 `3`），用 `Alt+LMB` 或 `Shift+Ctrl+LMB` 点骨骼；建议给骨架开启 **In Front / 在前面**，若仍选不中请确认「编辑 → 锁定物体模式」没有勾选
4. 点 **🔗 绑定当前顶点组到当前骨骼**：权重合并并改名成骨骼名，保持在权重绘制模式并自动选中合并后的顶点组
5. 再点下一个顶点组和骨骼，重复 3~4 即可连续绑定

> 姿态模式下也可以使用「🔍 查找附近顶点组 / ⚡ 绑定最近」作为辅助。

## 项目结构

```
blender-3dmigoto-importer/
├── io_import_3dmigoto.py    # 插件本体（单文件，安装这个）
├── README.md
└── LICENSE                  # MIT
```

## 已知限制 / Known Issues

- 不支持骨骼动画曲线、Blend Shape（变形目标）
- 终末地默认只导 LOD0
- INI 里复杂嵌套条件可能解析不全（游戏开关面板只覆盖常见写法）
- **⚠️ 鸣潮 / 终末地权重质量待解决**：鸣潮 Blend 每顶点最多 8 个 R8 影响、终末地骨骼编号是部件局部编号；虽然已做权重归一化，绑定 MMD 骨架后仍会出现“权重散成多块”的现象
- 少数 DDS 编码 Blender 无法原生读取，会退化为 PNG 转换

### 路线图 / TODO

- [ ] 鸣潮 / 终末地权重：限制每顶点影响数（前 4 强）、按部件独立做骨段匹配
- [ ] 批量自动绑定：`Bone_N` → MMD 骨骼全局映射（左右对称 + 父子层级约束）
- [ ] 从 MMD 官方模型传递权重（Data Transfer）补全缺失部件
- [ ] 更多 DDS 编码的兜底解码

## 更新日志 / Changelog

### v3.26.2 — 权重绘制选骨骼提示
- 顶点组面板和 README 补充权重绘制模式的骨骼选择方法：选「骨骼选择」模式，用 Alt+LMB / Shift+Ctrl+LMB 点骨骼
- 提示开启骨架 In Front、关闭「锁定物体模式」，并说明权重绘制一次只能选一根骨骼

### v3.26.1 — 权重绘制模式直接绑定
- 去掉「去姿态模式选骨骼」流程：在权重绘制模式里选中骨架和骨骼后，直接点「🔗 绑定当前顶点组到当前骨骼」
- 绑定后保持权重绘制模式，并自动选中合并后的顶点组
- 顶点组列表当前选中的组现在有明显的按下高亮效果

### v3.26.0 — 权重 ↔ 骨骼循环绑定
- 新增「🦴 去姿态模式选骨骼」：保留当前顶点组，自动切到骨架姿态模式选骨骼
- 新增「🔗 绑定并回权重模式」：绑定后自动回到权重绘制并选中合并后的顶点组，可连续绑定
- 姿态模式面板显示待绑定的顶点组与网格，可点 X 取消

### v3.25.9 — 骨骼绑定更方便
- 姿态模式下「顶点组」面板显示当前骨骼、是否已绑定同名顶点组
- 新增「🔍 查找附近顶点组」：按顶点到骨骼线段的加权平均距离排序，可直接点候选绑定
- 新增「⚡ 绑定最近」：一键把最近的顶点组绑定到当前骨骼
- 只选中骨架时，也会自动找到由它驱动的网格；顶点组面板同样会回退显示关联网格

### v3.25.8 — 移除顶点组里的 PMX 加载按钮
- 移除「顶点组」面板的「📂 从PMX加载骨架」按钮，推荐用 MMD tools 导入骨架后，在「骨骼管理」里使用「📥 提取MMD骨架」

### v3.25.7 — 骨骼列表滚动修复
- 修复「MMD 标准骨骼」与「其他骨骼」共用同一个 UIList 状态导致的滚动互相干扰、无法正常上下滚动的问题
- 两个骨骼列表现在各自独立滚动，最多显示 10 行并带滚动条；刷新/搜索后自动校正当选索引

### v3.25.6 — 左右镜像修复
- 原神 / 崩铁导入时在摆正的基础上自动沿 X 轴镜像并反转面绕序，修复角色左右镜像（与 XXMI 导入预设一致）
- 手动「镜像 X」现在叠加在自动校正之上，勾选后会再镜像一次

### v3.25.5 — 自动检测修复
- 游戏自动检测支持 INI 中没有 `GIMI` 路径标记的旧版原神 MOD（识别 GIMI 关键词、`vb1 = ...Blend` 写法和 `Resource\ZZMI\` 等命名空间）
- 游戏完全无法识别时，按模型包围盒判断 Y-up 并自动摆正，不再依赖手动选择游戏

### v3.25.4 — 简化导入界面
- 移除「自动摆正」开关，原神 / 崩铁 MOD 导入时始终自动摆正为 Z 轴向上、脚底落在 XY 平面

### v3.25.3 — 导入朝向默认值
- 「翻转面朝向」默认值改为关闭
- 原神 / 崩铁 MOD 默认自动摆正：原始 Y-up 坐标绕 X 轴 +90° 转为 Z-up，脚底统一落在 XY 平面
- 修复「X 旋转」「Z 旋转」实际旋转轴互换的问题
- 游戏格式自动检测补充 GIMI（原神）识别

### v3.25.x — 权重与终末地修复
- v3.25.2 GIMI 多部件模型修复：按部件名绑定各自的顶点/UV/权重流，恢复打包的同名 IB；根骨骼 0 号权重不再丢失或错位；按完整后缀匹配 BodyA/B/C、HeadA/B 的贴图
- v3.25.1 顶点权重归一化（鸣潮 8 影响、和不为 1 的问题）；终末地骨骼编号保持部件局部
- v3.25.0 终末地权重读取重写：识别 `*-Blend.buf` 的 uint16 权重 + uint16 骨骼布局
- v3.24.0 终末地 UV 修复：UV 槽位按名字选择、`f32@0` 优先 + 自动检测兜底

### v3.21–3.23 — 贴图、UV 与骨架
- 原生 DDS 加载（不再产生临时 PNG）；Alpha 全 0 贴图按不透明预览
- UV 逐缓冲区判定 + 网格面积/序列双尺子，混合编码（Sparxie）一次导入即正确
- PMX 骨架读取 + 自动对齐；点选绑定 🔗；移除内置骨架

### v3.18–3.20 — 贴图体系重建
- 贴图目录（catalog）：跨 INI、全文件夹、菜单图过滤、兄弟目录
- 贴图功能分类与按类型过滤
- 自动贴图按功能配对（部件池/槽位/hash/名称相似度/兄弟推导）

<details>
<summary>更早版本（v3.0 – v3.17）</summary>

- v3.17.0 鸣潮权重 & 面朝向修复；v3.16.0 模型缩放 & 骨骼管理重构；v3.15.0 骨骼管理面板
- v3.14.x MMD 骨架提取；v3.11.0 多贴图导入；v3.10.x 游戏开关按 MOD 切换、贴图浏览器恢复
- v3.9.0 网格变体面板重构；v3.8.x 多 MOD 支持；v3.7.x Alpha 管理与游戏开关联动
- v3.6.0 多贴图支持；v3.5.0 贴图预览；v3.4.0 面板布局；v3.3.0 高亮描边
- v3.2.0 性能优化；v3.1.0 游戏格式支持；v3.0.0 基础功能

</details>

## 许可证 / License

[MIT](LICENSE)
