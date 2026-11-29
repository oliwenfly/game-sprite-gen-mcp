# game-sprite-gen-mcp

English | [中文](README.zh-CN.md)

An image-generation MCP for AI clients: generate single images, edit single images, and generate or edit fixed 8-frame sprite animations.

| Source sheet (model output) | GIF preview |
| --- | --- |
| ![fox_cheer sprite sheet](example-fox-cheer.png) | ![fox_cheer animation](example-fox-cheer.gif) |

## Features

| Tool | Purpose |
| --- | --- |
| `generate_image` | Generate one image from a prompt |
| `edit_image` | Edit one image using reference images |
| `generate_animation` | Generate an 8-frame sprite animation from a prompt |
| `edit_animation` | Generate an 8-frame sprite animation from reference images |

Three local image tools are also available: `build_spritesheet`, `inspect_spritesheet`, and `remove_background`.

Animations are fixed at **8 frames (4 columns × 2 rows)** with a **2048×1024** generation canvas. Outputs include a single-row tile sheet, individual frames, a GIF preview, and `manifest.json`. Frame count and canvas size cannot be changed by parameters or prompts.

## Installation

### 1. Prepare Python

Requires Python 3.10+. Enable **Add Python to PATH** during installation.

Check your version:

```bash
python --version
```

On macOS / Linux:

```bash
python3 --version
```

### 2. Place the source

Unzip the project anywhere, for example:

```text
D:/game-sprite-gen-mcp
```

Dependencies are installed automatically on first launch, so an internet connection is required.

### 3. Configure the API

Copy or rename `config.example.json` to `config.json` and fill in your `apiKey`:

```json
{
  "baseUrl": "https://api.openai.com",
  "model": "gpt-image-2.5",
  "quality": "auto",
  "apiKey": "sk-your-key",
  "outDir": "generated/sprites",
  "timeoutMs": 600000,
  "transparent": false
}
```

| Field | Description |
| --- | --- |
| `apiKey` | Required; your image API key |
| `baseUrl` | API base URL; OpenAI-compatible gateways are supported |
| `model` | Generation model |
| `quality` | `low` / `medium` / `high` / `auto` |
| `outDir` | Output directory, default `generated/sprites` |
| `timeoutMs` | Request timeout, default 10 minutes |
| `transparent` | Generate transparent backgrounds by default |

Changes take effect immediately; no service restart is needed.

### 4. Add it to your AI client

Add this to your AI client's MCP configuration:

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

Only change the path in `args` to the directory where you placed the source. Use `python3` as `command` on macOS / Linux.

Restart the client and it is ready to use.

## Usage

### System prompt

Put this in your AI client's **system prompt**:

```text
Use spritegen MCP for all image generation. Do not use built-in image generation, do not write code, and do not call image APIs directly.

Single image, no reference → generate_image
Single image, with reference → edit_image
Animation, no reference → generate_animation
Animation, with reference → edit_animation

“Animation”, “sprite sheet”, “sequence”, “frames”, and “gif” all mean animation. Never call a single-image tool for animation.
Animations are fixed at 8 frames, 4×2 grid, 2048×1024 canvas. There is no size parameter.

Single-image tools can pass size.
Pass reference images as original absolute paths, up to 3. They are labeled 图1, 图2, 图3 in upload order; use these labels in prompts.
Do not crop, resize, split, or preprocess reference images. The server handles scaling.
generate_animation motions: at most 8 lines. edit_animation motions: one overall action description.
```

Then just tell the AI what you want.

### Generate a single image

> Use spritegen to generate a fox avatar, 1024x1024

Single-image tools accept `size`, for example `1024x1024` or `1536x1024`.

### Edit a single image

> Use spritegen to make this image blue: D:/work/fox.png

Supports 1–3 reference images, labeled 图1, 图2, 图3 in upload order. You can write prompts like “use 图2's colors”. Use absolute paths. Images are uploaded unchanged unless they exceed the size limit, in which case they are scaled down proportionally.

### Generate an animation

> Use spritegen to make an 8-frame fox running sprite animation with a transparent background

Animations are fixed at 8 frames, a 4×2 grid, and a 2048×1024 canvas. Frame count and size cannot be specified.

### Animate from references

> Use spritegen to turn D:/work/fox.png into a waving animation

`edit_animation` uploads the reference images to the model, which preserves the existing art style, face, outfit, and colors. It supports 1–3 reference images, labeled 图1, 图2, 图3 in upload order. In `motions`, you can write things like “use 图2's motion and 图3's colors”. Use absolute paths. Oversized images are scaled down proportionally; they are never cropped, split, or cut out.

## Output

Outputs go under `outDir`, with a new directory created for each call.

Animation output example:

```text
generated/sprites/anim-20261129-1330-a3f1/
  spritesheet.png   single-row tile sheet
  frame-0.png ...   individual frames
  preview.gif       GIF preview
  contact.png       contact sheet
  overlay.png       alignment check
  manifest.json     atlas data
  source.png        original grid image from the model
  reference-1.png   reference image 1 actually uploaded (edit_animation only)
  reference-2.png   reference image 2, when provided
  reference-3.png   reference image 3, when provided
```

Single-image output example:

```text
generated/sprites/image-20261129-1330-a3f1/
  image-20261129-1330-a3f1.png
```

## License

MIT, see [LICENSE](LICENSE).
