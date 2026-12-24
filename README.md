# Badminton Highlight Editor (Agent Skill)

一个用于自动剪辑羽毛球比赛精彩回合的 Agent Skill（兼容 Antigravity 等支持 `SKILL.md` 的 AI Agent），内置方向矫正、60fps 击球瞬态音画同步校准与零漂移精确拼接导出脚本。

## 核心标准

- **按剪辑日期集中归档**。当天剪好的视频统一放进 `精彩剪辑/YYYY-MM-DD/`，方便一次选中全部 MP4 发布。同一天分几次剪、原片是哪天拍的，都放在同一个文件夹。原片留在原处，预览和质检文件放在临时目录。如有回合目录，与成片放在一起并使用相对链接。
- **纯剪辑、不加特效**：100% 保留原声与 `1.0x` 原速，不加 BGM、滤镜、慢动作或花哨转场（仅切点 15ms 微淡入淡出防爆音）。
- **原画质原帧率**：保留原生分辨率（如 `1920×1080`）、严格恒定原生帧率（如 `60 fps` CFR）与 `BT.709` 色彩；导出为全平台硬件友好的 `H.264 High@L4.2`（`-bf 0` 无 B 帧重排延迟、1 秒关键帧、`AAC 48 kHz 立体声 256 kbps`、`+faststart`）。
- **正向无镜像横屏**：先抽帧核验方向再旋转（支持 `none` / `flip180` / `cw90` / `ccw90`），彻底清除 MP4 Display Matrix 旋转标记。
- **精选精彩球**：自动通看全片并结合击球声密度筛选多拍、跳杀、救球、网前对决等精彩回合，剔除捡球、休息、短拍失误与镜头遮挡片段。
- **音画精准校准 & 零漂移拼接**：
  - 导出前通过 60fps 接触表实测近场击球画面与声音起始点延迟（例如部分 Android/vivo 手机 60fps 录像原生存在约 `90–95 ms` 音频滞后），通过 `--audio-advance-ms` 精确补偿。
  - 采用 `-copyts` + 帧边界对齐 + 采样级精确裁切（`48 kHz / 60 fps = 800 samples/frame`），保证每段音视频时长差为 `0.00 ms`，多段拼接零累积漂移。
  - 导出后自动复核 MP4 封装盒（`elst`/`ctts`/`stts`/Level）并生成 60fps 触球核验图。

## 目录结构

```text
badminton-highlight-editor/
├── SKILL.md                         # Agent Skill 主指令文件
├── README.md                        # 项目说明
└── scripts/
    ├── inspect_and_preview.py       # 探测参数、输出方向测试帧、生成正向带时间戳预览切片与音频密度
    ├── check_av_sync.py             # 60fps 击球瞬间音画同步测量 & 导出成品封装/同步质检
    └── export_highlights.py         # 零漂移、采样级精确对齐的精彩回合导出器
```

## 安装与复用

### 1. 依赖环境

- Python 3.9+
- Python 包：`imageio-ffmpeg`、`numpy`、`Pillow`（无需单独配置系统 `ffmpeg` PATH）

```bash
pip install imageio-ffmpeg numpy Pillow
```

### 2. 作为 Agent Skill 安装

**方式 A：工作区级（推荐，仅在你的视频目录生效）**

```bash
git clone https://github.com/lukasindeed/badminton-highlight-editor.git .agents/skills/badminton-highlight-editor
```

**方式 B：全局级（所有工作区自动生效）**

```bash
# macOS / Linux
git clone https://github.com/lukasindeed/badminton-highlight-editor.git ~/.gemini/config/skills/badminton-highlight-editor

# Windows (PowerShell)
git clone https://github.com/lukasindeed/badminton-highlight-editor.git "$env:USERPROFILE\.gemini\config\skills\badminton-highlight-editor"
```

安装后，直接把本地视频或 Google Drive 链接交给 Agent，说一句「帮我剪这个羽毛球视频」即可自动按完整流程执行。

## 脚本独立用法示例

```bash
# 1. 探测原片参数并输出 5 种方向测试帧
python scripts/inspect_and_preview.py --src input.mp4 --out-dir ./tmp --probe-only

# 2. 确认方向（如 flip180）后生成带原片时间戳的预览切片
python scripts/inspect_and_preview.py --src input.mp4 --out-dir ./tmp --rotate flip180

# 3. 抽帧测量近场击球音画延迟（生成 60fps 触球接触表）
python scripts/check_av_sync.py --video input.mp4 --rotate flip180 --out-dir ./tmp/sync_src --windows "42-55,91-101,161-171"

# 4. 按实测延迟补偿，导出到工作区当天的成片目录
python scripts/export_highlights.py \
  --src input.mp4 \
  --workspace . \
  --rotate flip180 \
  --fps 60 \
  --crf 16 \
  --audio-advance-ms 90 \
  --clips "42.00-55.30,60.20-66.80,90.90-101.00"

# 5. 成片封装与 60fps 触球同步验收
python scripts/check_av_sync.py --video "<导出时打印的实际成片路径>" --rotate none --out-dir ./tmp/sync_verify --verify --expected-fps 60
```

默认使用电脑本地日期，首次导出自动建目录，后续导出复用当天目录。同名成片自动加上 `_02`、`_03` 等序号，实际路径见 `Saved:`。跨午夜处理同一批视频时，统一传入 `--edit-date YYYY-MM-DD` 指定开始剪辑的日期。也可用 `--out` 代替 `--workspace` 指定完整路径，已有文件不会被覆盖。
