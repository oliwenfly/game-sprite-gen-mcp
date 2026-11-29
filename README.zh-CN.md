# game-sprite-gen-mcp

[English](README.md) | 中文

给 AI 客户端用的生图 MCP：生成单图、改单图，以及生成/修改固定 8 帧序列帧动画。

| 原图（模型输出的瓦片图） | GIF 预览 |
| --- | --- |
| ![fox_cheer 序列帧瓦片图](example-fox-cheer.png) | ![fox_cheer 序列帧 GIF](example-fox-cheer.gif) |

## 功能

| 工具 | 用途 |
| --- | --- |
| `generate_image` | 根据文字生成一张图 |
| `edit_image` | 根据参考图改一张图 |
| `generate_animation` | 根据文字生成 8 帧序列帧动画 |
| `edit_animation` | 根据参考图生成 8 帧序列帧动画 |

另外提供 3 个本地图片处理工具：`build_spritesheet`、`inspect_spritesheet`、`remove_background`。

序列帧固定为 **8 帧（4 列 × 2 行）**，生成画布固定为 **2048×1024**，交付为单行 8 列瓦片图、单帧、GIF 预览和 `manifest.json`。帧数和画布不能通过参数或提示词修改。

## 安装

### 1. 准备 Python

需要 Python 3.10+。安装时勾选 **Add Python to PATH**。

检查版本：

```bash
python --version
```

macOS / Linux 用：

```bash
python3 --version
```

### 2. 放置源码

把项目解压到任意目录，例如：

```text
D:/game-sprite-gen-mcp
```

第一次启动时会自动安装依赖，需要联网。

### 3. 配置 API

把 `config.example.json` 复制/改名为 `config.json`，填入你的 `apiKey`：

```json
{
  "baseUrl": "https://api.openai.com",
  "model": "gpt-image-2.5",
  "quality": "auto",
  "apiKey": "sk-你的Key",
  "outDir": "generated/sprites",
  "timeoutMs": 600000,
  "transparent": false
}
```

| 字段 | 说明 |
| --- | --- |
| `apiKey` | 必填，生图接口的 Key |
| `baseUrl` | 接口地址，支持 OpenAI 兼容网关 |
| `model` | 生图模型 |
| `quality` | `low` / `medium` / `high` / `auto` |
| `outDir` | 产物目录，默认 `generated/sprites` |
| `timeoutMs` | 请求超时，默认 10 分钟 |
| `transparent` | 是否默认生成透明背景 |

改完配置立即生效，不用重启服务。

### 4. 配置到 AI 客户端

在 AI 客户端的 MCP 配置中加入：

```json
{
  "mcpServers": {
    "spritegen": {
      "command": "python",
      "args": ["D:/game-sprite-gen-mcp/mcp_server.py"]
    }
  }
}
```

只需要把 `args` 里的路径换成你实际放置源码的目录。macOS / Linux 的 `command` 写 `python3`。

重启客户端即可使用。

## 使用

### 调用规范提示词

放进 AI 客户端的**系统提示词**即可：

```text
只用 spritegen MCP 生图，不用内置生图，不写代码，不直接调 API。

单图无参考图 → generate_image
单图有参考图 → edit_image
动画无参考图 → generate_animation
动画有参考图 → edit_animation

“动画/序列帧/精灵图/多帧/gif”都算动画，不许调用单图工具。
动画固定 8 帧、4×2、2048×1024，没有 size 参数。

单图可以传 size。
参考图传原始绝对路径，最多 3 张，按顺序叫图1、图2、图3，提示词里用这些编号区分。
不要裁剪、缩放、拆分或预处理参考图，服务端会处理。
generate_animation 的 motions 最多 8 行；edit_animation 的 motions 是一句整体动作。
```

直接对 AI 说你想做什么。

### 生成单图

> 用 spritegen 生成一张狐狸头像，1024x1024

单图工具可以传 `size`，例如 `1024x1024`、`1536x1024`。

### 修改单图

> 用 spritegen 把这张图改成蓝色：D:/work/fox.png

支持 1～3 张参考图，按传入顺序标为图1、图2、图3，提示词里可以直接写“按图2配色”。路径请给绝对路径；未超限时原样上传，超限时服务端会自动等比缩放。

### 生成序列帧动画

> 用 spritegen 做一个狐狸奔跑的序列帧，透明背景

序列帧固定 8 帧、4×2 网格、2048×1024 画布，不能指定帧数或尺寸。

### 根据参考图生成动画

> 用 spritegen 把 D:/work/fox.png 做成挥手动画

`edit_animation` 会把参考图真正上传给模型，适合保持已有角色的画风、脸、服装和颜色。支持 1～3 张参考图，按传入顺序标为图1、图2、图3；`motions` 里可以写“按图2的动作、图3的配色”。路径用绝对路径，超限时会自动等比缩放，不裁剪、不拆分、不抠图。

## 产物

产物在 `outDir` 下，每次调用自动生成独立目录。

序列帧目录示例：

```text
generated/sprites/anim-20261129-1330-a3f1/
  spritesheet.png   单行 8 列瓦片图
  frame-0.png ...   单帧
  preview.gif       GIF 预览
  contact.png       联系图
  overlay.png       对齐检查图
  manifest.json     图集信息
  source.png        模型生成的原始网格图
  reference-1.png   实际上传的参考图1（仅改动画）
  reference-2.png   实际上传的参考图2（传了才有）
  reference-3.png   实际上传的参考图3（传了才有）
```

单图目录示例：

```text
generated/sprites/image-20261129-1330-a3f1/
  image-20261129-1330-a3f1.png
```

## License

MIT，见 [LICENSE](LICENSE)。
