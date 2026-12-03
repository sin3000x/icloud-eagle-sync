# icloud-eagle-sync

按**文件内容哈希（SHA-256）**双向同步「iCloud 普通层级文件夹」与「移动硬盘 Eagle 资源库（`.library`）」的轻量级工具（零第三方 Python 依赖，支持 macOS）。

## 核心特性

1. **目录结构完全解耦**：按文件内容哈希匹配，你在 iCloud 里随便移动目录、调整层级，Eagle 侧不会重复导入也不会误删；Eagle 里的标签与分类不受任何影响。
2. **双向新增同步**：
   - iCloud 独有素材 → 调用 Eagle 官方 HTTP API（`localhost:41595`）导入，自动生成缩略图与索引；
   - Eagle 独有素材 → 复制回 iCloud 的 `_From_Eagle/` 目录，不打乱你现有的文件夹层级。
3. **双向重命名同步（乱码 → 可读文字）**：
   - 任何一侧改名，下次同步自动同步到另一侧（iCloud 侧**原地改名**，保留原目录）；
   - 首次同步或双边同时改名时，默认启用 `readable` 策略：**自动识别可读中文/英文名称并覆盖乱码/哈希/相机编号（如 `IMG_8492`、`a8f3d9c12e4b`）**，两边都可读时交互询问你选哪一个。
   - **安全机制**：由于 Eagle 的 HTTP API 不支持直接改名，配套提供了一个极简官方插件 [`eagle-rename-helper/`](eagle-rename-helper/)，通过 Eagle 官方 Plugin API (`item.save()`) 100% 安全改名，绝不直接篡改 `metadata.json`。
4. **安全同步删除（基于三方快照 + 回收站）**：
   - 状态数据库默认保存在移动硬盘 `.library` 同级目录（`<库名>.sync_state.db`），移动硬盘一年插几次都能精准识别「上次同步后哪边手动删除了」；
   - 首次同步绝不删除任何文件；
   - 所有删除均移入 **Eagle 回收站** 或 **macOS 废纸篓**（完全可恢复，绝不物理 `rm`）。
5. **1TB 大库与 iCloud 云端占位符友好**：
   - SQLite 缓存 `(路径/ID, 文件大小, 修改时间) -> SHA-256`，日常扫描秒级完成；
   - 未下载到本地的 `.icloud` / APFS dataless 云端占位符默认支持「精确字节大小唯一匹配（0 下载）」，真正需要导入的新文件支持按需下载，并可选 `--evict-after-download` 边下边释放本地空间。

---

## 安装与准备

### 1. 环境要求
- macOS + 系统自带 `python3`（3.9+，无需 `pip install` 任何依赖）
- Eagle 桌面端

### 2. 加载配套重命名插件（一次性操作）
因为 Eagle 本地 HTTP API 不支持修改素材名称，建议加载自带的 `eagle-rename-helper` 插件：
1. 打开 Eagle → 菜单栏「插件」→「开发者选项」→「导入本地插件项目（Load Unpacked / 导入开发中的插件）」；
2. 选择本项目的 `eagle-rename-helper` 文件夹即可。

---

## 日常使用方式

### 方式一：图形界面（推荐）
直接双击 Finder 中的 [`启动图形界面.command`](启动图形界面.command)，或在终端运行：

```bash
python3 ~/Developer/icloud-eagle-sync/gui.py
```

界面会自动在浏览器中打开（支持深色/浅色模式），提供：
- 原生 macOS Finder 文件夹选择对话框（自动记住上次选过的路径）；
- 实时检测 Eagle 状态、当前打开的库是否匹配、以及重命名插件是否在线；
- 点击 **「1. 扫描预览 (Dry-Run)」** 后，按分类卡片与标签页查看所有待同步项；
- 对两边都具可读性的重命名冲突，直接在表格里点击 **「用 iCloud」/「用 Eagle」/「跳过」**；
- 确认无误后点击 **「2. 确认执行同步」** 并实时查看进度日志。

---

### 方式二：命令行（插上移动硬盘后）

1. 插上移动硬盘，打开 Eagle 并**切换到对应的冷备份资源库**；
2. （可选但推荐）在 Eagle 里打开「**iCloud Sync Rename Helper**」插件窗口（保持打开即可自动完成 Eagle 侧重命名；即使没开，工具也会生成 `.pending_renames.json` 供你稍后一键应用）；
3. **先运行 Dry-Run 预览**（默认不改任何文件）：

```bash
python3 ~/Developer/icloud-eagle-sync/sync_tool.py \
  --icloud "/Users/你的用户名/Library/Mobile Documents/com~apple~CloudDocs/你的素材文件夹" \
  --eagle "/Volumes/你的移动硬盘/你的备份库.library"
```

4. 检查终端打印的同步计划摘要，确认无误后加上 `--apply` 正式执行：

```bash
python3 ~/Developer/icloud-eagle-sync/sync_tool.py \
  --icloud "/Users/你的用户名/Library/Mobile Documents/com~apple~CloudDocs/你的素材文件夹" \
  --eagle "/Volumes/你的移动硬盘/你的备份库.library" \
  --apply
```

---

## 常用可选参数

| 参数 | 说明 |
| :--- | :--- |
| `--apply` | 真正执行同步（不加此参数时永远只是 Dry-Run 预览） |
| `--no-delete` | 安全开关：本次同步不执行任何删除，只增、只改名 |
| `--conflict-policy <策略>` | 冲突策略：`readable`（默认，优先可读名称）、`icloud`、`eagle`、`newer`、`ask`、`skip` |
| `--evict-after-download` | 对按需下载的云端占位符，导入硬盘后自动 `brctl evict` 释放本地磁盘空间 |
| `--strict-cloud` | 关闭云端占位符精确字节大小匹配，强制 `--apply` 时逐个下载校验真实哈希 |
| `--from-eagle-dir <目录名>` | 修改 Eagle 独有文件导回 iCloud 时的存放目录名（默认 `_From_Eagle`） |

---

## 运行测试

```bash
cd ~/Developer/icloud-eagle-sync
python3 -m unittest discover -s tests -v
```
