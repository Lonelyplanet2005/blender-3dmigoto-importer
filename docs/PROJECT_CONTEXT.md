# 项目上下文摘要（给后续对话用）

## 项目
- 单文件 Blender 插件：`io_import_3dmigoto.py`（仓库根 `C:\Users\14623\Desktop\blender-3dmigoto-importer`）
- 当前版本 **3.21.1**（`bl_info` version (3,21,1)），装好的副本在
  `C:\Users\14623\AppData\Roaming\Blender Foundation\Blender\4.3\scripts\addons\io_import_3dmigoto.py`
- Blender：便携版 4.3.2 RC，`E:\blender-4.3.2-candidate+...\blender.exe`
- 原版备份：`io_import_3dmigoto.original-3.16.0.py.bak`（不要改成 .py，否则会被误装）
- `.git` 是坏的（无 refs），没有版本管理；改前先备份
- MOD 库：`C:\Users\14623\Desktop\mod\{原神,星铁,终末地,绝区零,鸣潮}`

## 本次会话完成的功能（v3.18 → 3.21.1）
1. **贴图发现（catalog）**：`build_texture_catalog()` — 判定 MOD 根目录、读同目录+上级所有 INI（含 `img.ini`）、解析 `filename =`、大小写/纯文件名/多级子目录兜底；列表 = 全文件夹贴图（INI 引用优先，其次 DDS，末尾 INI 引用的 png/jpg），过滤 `toggles/res_gui/buttonui` 等菜单图；扫描上限 4 万文件。
2. **贴图功能分类**：`classify_texture_ex()` / `type_from_name()` / `probe_texture_type()` — 证据权重：INI 资源名(4) > 文件名(3) > 目录(2.5) > DDS头/像素(1.5)。类型：diffuse/normal/lightmap/materialmap/fx/alpha/outline/shadow。像素判定：BC5=法线、单通道=遮罩、蓝色主导=法线、黄绿RG=光照、近纯色/全透明=alpha。结果缓存 `%TEMP%\migoto_tex\tex_types.json`（带版本号 v3）。
3. **自动贴图配对**：`build_section_texture_map()` — 候选组优先级 explicit(INI槽位) → Component-N 池 → override hash → 名称相似度；diffuse 只取 diffuse/unknown，同部件多张时优先不透明；特殊图来自可信组或“兄弟贴图推导”（Diffuse↔LightMap 同 stem）；同 hash 组共享（Deniafield）；单 draw call 兜底只挑 diffuse。落位：Base Color / Normal Map / Specular / Emission；alpha 仅遮罩和头发连接。
4. **逐缓冲区 UV 自动判定**：`read_uvs(..., positions, indices)` — 候选过滤（有效率≥80%、UV跨度≥0.02）+ **网格面积相关性**（UV三角形面积 vs 3D面积）裁决，接近时优先 UV0 和浮点编码。解决 Sparxie 混合格式（Body f32@4、Hair/Head hf@4）。
5. **原生 DDS 加载**：`load_dds(..., use_alpha=False)` 直接 `bpy.data.images.load(dds)`，图像路径指向 MOD 真实文件（不再生成临时 PNG），像素与 Pillow 一致（差 0.0000）。BC7 全零 alpha 用 `alpha_mode='NONE'` 解决“贴图整片透明”；仅 alpha 遮罩/有真实 alpha 的头发用 STRAIGHT。
6. 其他修复：`Component(\d+)` 正则转义 bug、临时 PNG 同名覆盖（改用路径 MD5）、对象级 `migoto_tex_assign` 支持 Auto Fill 重建整套材质、`load_special_textures` 默认开启、贴图类型过滤下拉框。

## 关键函数索引
- 贴图：`build_texture_catalog` / `classify_texture_ex` / `probe_texture_type` / `type_from_name` / `type_from_folder` / `build_section_texture_map` / `choose_section_texture` / `_find_sibling_texture` / `_alpha_usable`
- UV/IO：`read_uvs` / `read_positions` / `read_indices` / `read_blend_weights` / `load_mesh_data`
- 材质：`load_dds` / `make_material` / `assign_textures_to_material` / `dds_to_png`
- 导入：`IMPORT_OT_3dmigoto._run`（贴图块在 mesh 加载后）
- UI：`MIGOTO_OT_load_textures` / `MIGOTO_UL_texture_list`（含 `filter_items` 类型过滤）/ `MIGOTO_PT_panel`
- 模型：`parse_ini_full`（draw_calls 带 `hash`/`textures`）、`resolve_resources`

## 测试与验证
- 无 Blender 单测：`python tests/test_textures.py`（分类/目录/贴图列表/自动配对断言），`tests/audit_all.py`（全库审计）
- 真机：`blender.exe -b --factory-startup -P tests/blender_smoke.py`（导入 4 MOD + Load + AutoFill + 注册）
- 真机报告：`tests/blender_assign_report.py`（每个材质的贴图落位）
- 假 bpy：`tests/harness.py`

## 已知限制 / 待办
- Denia interface 部件 0/1/2/5/6/7、AriaSukumizu 部分部位无贴图：MOD 本身没提供替换图
- 极少数 DDS 格式 Blender 原生读不了 → 退化为 PNG
- 名称相似度仍是启发式，个别 MOD 可能需要手动挑图
- UI 面板文字/标签没有做多语言统一
