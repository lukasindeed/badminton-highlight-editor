# Badminton Highlight Editor (Agent Skill)

一个用于自动剪辑羽毛球比赛精彩回合的 Agent Skill（兼容 Antigravity 等支持 `SKILL.md` 的 AI Agent），内置方向矫正、**连续多局逐分追踪与自动空白角 BWF 实时比分牌**、60fps 击球瞬态音画同步校准与零漂移精确拼接导出脚本。

## 核心标准

- **每轮合成一条，单打和双打分开**。同一次剪辑的多段原片、多局比赛按顺序合并。只有同时包含单打和双打时才输出两条，混双归双打。同一天不同轮次各自成片。
- **按剪辑日期集中归档**。当天剪好的视频统一放进 `精彩剪辑/YYYY-MM-DD/`，方便一次选中全部 MP4 发布。同一天分几次剪、原片是哪天拍的，都放在同一个文件夹。原片留在原处，逐球记分与整轮清单保存在独立工程目录，预览和质检文件可放在临时目录。如有回合目录，与成片放在一起并使用相对链接。
- **简洁剪辑、不加花哨特效**：100% 保留原声与 `1.0x` 原速，不加 BGM、滤镜、慢动作、字幕、水印或花哨转场（仅切点 15ms 微淡入淡出防爆音），仅在比赛画面自动检测的空白角落叠加轻量 BWF 风格实时比分牌（纯训练/热身片可不传 `--score-json` 保持纯剪辑）。
- **原画质原帧率**：保留原生分辨率（如 `1920×1080`）、严格恒定原生帧率（如 `60 fps` CFR）与 `BT.709` 色彩；导出为全平台硬件友好的 `H.264 High`（按分辨率和帧率选用 L4.2、L5.1 或 L5.2）（`-bf 0` 无 B 帧重排延迟、1 秒关键帧、`AAC 48 kHz 立体声 256 kbps`、`+faststart`）。
- **正向无镜像横屏**：先抽帧核验方向再旋转（支持 `none` / `raw` / `flip180` / `cw90` / `ccw90`），彻底清除 MP4 Display Matrix 旋转标记。
- **精选精彩球**：自动通看全片并结合击球声密度筛选多拍、跳杀、救球、网前对决等精彩回合，剔除捡球、休息、短拍失误与镜头遮挡片段。
- **连续多局实时记分 & 自动空白角选位**：
  - **15分制 / 21分制（打平加赛制 + 封顶分）**：自动推断赛制（15分制 21 分封顶、21分制 30 分封顶，可手动指定），自动显示 `加赛` / `局点` / `胜局` 徽标。
  - **多信号判定新的一局**：结合到达局点获胜、双方换边、换对手/换人、局间休整自动分局；按人/球衣特征绑定行列（换边后分数跟人走、同对手多局自动累加局分、换对手自动清零开新局）。
  - **全片逐分记账 + 校验**：对连续原片的每一分逐一记账，精彩球剪辑显示真实比赛比分并在落地瞬间 `450 ms` 金色 `+1` 闪烁；内置发球权连续性与单双打发球区奇偶站位校验，防止漏分错分。
  - **自动空白角选位与叠图预检**：对旋转后的精彩回合帧做亮度归一化运动热力图 + 背景纹理复杂度 + 顶灯高光眩光评分，在四个角落（左上/右上/左下/右下）自动择优微调，导出前生成 2×2 诊断预检图（也支持 `--score-pos` 手动指定角位或 `X,Y` 坐标）。
- **音画精准校准 & 零漂移拼接**：
  - 导出前通过 60fps 接触表实测近场击球画面与声音起始点延迟（例如部分 Android/vivo 手机 60fps 录像原生存在约 `90–95 ms` 音频滞后），通过 `--audio-advance-ms` 精确补偿。
  - 采用 `-copyts` + 帧边界对齐 + 采样级精确裁切（`48 kHz / 60 fps = 800 samples/frame`），比分牌通过单路累计微秒级精确 `ffconcat` 在旋转后叠加，保证每段音视频时长差为 `0.00 ms`，多段拼接零累积漂移。
  - 导出后自动复核 MP4 封装盒（`elst`/`ctts`/`stts`/Level）并生成 60fps 触球核验图。

## 整轮剪辑与复核

- 同一模式的自动选位片段共用计分牌尺寸和坐标，先适配画布再叠加。单段手动设置优先，成片旁的 `.<片名>.meta.json` 按实际位置记录 `unified` 及逐段坐标。
- 预览默认宽度 960 像素、15 fps。击球声聚类生成 `rally_candidates.json` 供人工复核。用 `check_av_sync.py --top-k 2` 优先检查近场触球。
- 多段续局在后段的第一局写 `"continue_game": true` 或 `"new_game_reason": "file_split"`。程序合并同一局的记录后推断赛制。已知赛制时可直接填 `format`，避免未完赛时产生歧义。双打可填 `server_member` 检查发球轮转。
- 导出、校验和选位均接受数组或含 `entries` 数组的对象。命令行 `--prefix` 设置文件名前缀，`--placement-dir` 存放联合诊断图。默认生成章节和回合目录。原有自定义目录保留原文件，新目录使用编号并提供旧目录链接。仅采用与成片 SHA-256 匹配的元数据。
- `cleanup_scratch.py` 默认预览，`--apply` 只清理 `.edit/render-cache/` 直接子文件中的 `*.npy`、`*.pcm` 和程序生成的计分牌 PNG。不递归删除目录。记分、清单和同步参数应另存至持久工程目录。

## 目录结构

```text
badminton-highlight-editor/
├── SKILL.md                         # Agent Skill 主指令文件
├── README.md                        # 项目说明
└── scripts/
    ├── inspect_and_preview.py       # 探测参数、输出方向测试帧、生成正向带时间戳预览切片与音频密度
    ├── scoreboard.py                # 15/21分制多局记分校验引擎、运动热力图空白角选位与 BWF 卡片渲染器
    ├── check_av_sync.py             # 60fps 击球瞬间音画同步测量 & 导出成品封装/同步质检
    ├── export_highlights.py         # 单个源视频的回合剪辑、音画校准与比分牌叠加
    ├── cleanup_scratch.py             # 预览或清理专用缓存目录中的指定文件
    └── export_round.py              # 整轮汇总，按单打和双打分别导出
```

## 安装与复用

### 1. 依赖环境

- Python 3.11+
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

安装后，直接把本地视频或 Google Drive 链接交给 Agent，说一句「帮我剪这个羽毛球视频」即可自动按完整流程执行（含逐分追踪与自动空白角实时比分牌）。

## 脚本独立用法示例

```bash
# 1. 探测原片参数并输出 5 种方向测试帧
python scripts/inspect_and_preview.py --src input.mp4 --out-dir ./tmp --probe-only

# 2. 确认方向（如 flip180）后生成带原片时间戳的预览切片
python scripts/inspect_and_preview.py --src input.mp4 --out-dir ./tmp --rotate flip180

# 3. 校验逐分记录 JSON（含发球连续性、单双打发球区奇偶校验、15/21分制自动推断）
python scripts/scoreboard.py validate --score-json ./tmp/match_score.json

# 4. 自动检测空白角并输出 2x2 热力图与实拍叠图预检（支持 --pos 手动覆盖）
python scripts/scoreboard.py detect-zone \
  --src input.mp4 \
  --rotate flip180 \
  --score-json ./tmp/match_score.json \
  --out-dir ./tmp/placement

# 5. 抽帧测量近场击球音画延迟（生成 60fps 触球接触表）
python scripts/check_av_sync.py --video input.mp4 --rotate flip180 --out-dir ./tmp/sync_src --windows "42-55,91-101,161-171"

# 6. 每段原片完成前五步后，按下方示例写好清单，整轮只运行一次
python scripts/export_round.py --manifest ./tmp/round.json --workspace .

# 7. 成片封装与 60fps 触球同步验收
python scripts/check_av_sync.py --video "<导出时打印的实际成片路径>" --rotate none --out-dir ./tmp/sync_verify --verify --expected-fps 60
```

### 整轮清单

在 `tmp/round.json` 中按播放顺序列出本轮素材。路径可用绝对路径或相对于清单的路径。每段分别填写核验后的方向、帧率和实测音频提前量。

```json
[
  {"src":"../input.mp4","score_json":"match_score.json","rotate":"flip180","fps":60,"audio_advance_ms":90,"placement_preview":"a.jpg"},
  {"src":"../second.mp4","score_json":"second_score.json","rotate":"raw","fps":60,"audio_advance_ms":0,"placement_preview":"b.jpg"}
]
```

比分文件顶层的 `mode` 必填。两份都是 `singles` 时仅输出 `单打_精彩剪辑.mp4`，两份都是 `doubles` 时仅输出 `双打_精彩剪辑.mp4`，两种都有时各输出一条。若同一原片中途从单打转为双打，用原始时间戳分别记分并把该原片列两次。纯剪辑时可将 `"score_json":"match_score.json"` 换成 `"mode":"singles","clips":"42-55,61-72"`。

每组按清单顺序拼接，视频只编码一次，音频在拼接后统一编码为 AAC。同组规格不同时按最大像素面积的画幅等比缩放、补边，以组内最高帧率原速输出。临时分段自动清理。

默认按本地日期归档，跨午夜可传 `--edit-date YYYY-MM-DD` 指定开始剪辑的日期。重名自动加 `_02`、`_03` 等序号，实际路径见 `Saved:`。单独指定一个源文件的输出路径仍可用 `python scripts/export_highlights.py --src input.mp4 --score-json ./tmp/match_score.json --out reel.mp4`。

### 校验与回归测试

```bash
python scripts/scoreboard.py validate --manifest ./tmp/round.json
python scripts/scoreboard.py detect-zone --manifest ./tmp/round.json --out-dir ./tmp/placement
python -X utf8 -m unittest discover -s tests -v
```

测试在临时目录生成合成素材。若同级目录已安装 B 站和抖音技能，还会验证本地扫描和封面生成。测试不登录或上传。
