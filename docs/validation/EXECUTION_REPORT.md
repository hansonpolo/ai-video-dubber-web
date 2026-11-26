# 执行与验收报告

执行日期：2026-11-26（UTC）
项目：AI-Video-Dubber-Web `0.1.0`

## 1. 环境与输入检查

实际环境：

- Ubuntu 22.04.5 LTS，x86_64，4 vCPU，约 31 GiB RAM，无 NVIDIA GPU。
- Python 3.10.12；Node.js 22.22.3 / npm 10.9.8。
- FFmpeg 4.4.2、ffprobe 4.4.2；包含 `libass`、`libx264`、`alimiter`、`loudnorm`、`silencedetect`，系统有 Noto CJK 字体。
- 无可用的翻译 LLM、云 ASR/TTS、pyannote 或 F5-TTS 凭证/权重；未发现与本任务匹配的 `OPENAI_API_KEY`、`HF_TOKEN`。
- PyPI 与 GitHub 可用；Hugging Face Python 客户端直连失败，`hf-mirror.com` 可访问，最终通过镜像用 `curl` 下载 ASR 模型。

工作区开始时只发现一个视频候选：

`<workspace>/.autocase/input/attachments/4K修复-诸葛亮骂死王朗.mp4`

文件大小 51,480,235 字节。ffprobe 实测：

- 容器：MOV/MP4/M4A/3GP/3G2/MJ2。
- 时长：449.110 秒。
- 视频：H.264，852×480，30 fps。
- 音频：AAC，48,000 Hz，双声道。
- 文件名中的“4K”与实际分辨率不符，报告以 ffprobe 为准。

参考源码包已解压到：

`<workspace>/.reference/reference_repos/`

包含 VideoLingo、pyvideotrans、F5-TTS、CosyVoice。只阅读了断句、翻译、音频任务、参考音、对齐和混音相关实现；本项目未复制其完整源码。来源 commit 与许可证记录见 `THIRD_PARTY_NOTICES.md`。

## 2. 实际完成的工程

已交付 FastAPI 后端、持久化任务状态、后台 Worker、适配器注册、FFmpeg 媒体处理、确定性对齐器、SRT/ASS 渲染、原生 Web UI、HTTP API、启动脚本、Dockerfile/Compose、测试和 README。

关键实现位置：

- `dubber/pipeline.py`：阶段编排、重译/重合成、续跑。
- `dubber/alignment.py`：间隙容量流分配、变速、失败/重译状态、重叠校验。
- `dubber/audio.py`：48 kHz 立体声采样级音轨放置。
- `dubber/jobs.py`：任务锁、原子状态、日志、备份恢复、译文编辑。
- `dubber/media.py`：探测、抽轨、静音检测、混音、软字幕/遮罩/模糊渲染。
- `dubber/adapters/`：ASR、翻译、分离、说话人、TTS 的统一接口与实现。
- `dubber/web/`：拖拽上传、真实进度/日志、双播放器、下载和译文编辑。

## 3. 实际执行的主要命令

```bash
# 媒体探测
ffprobe -v error -show_format -show_streams -of json \
  '.autocase/input/attachments/4K修复-诸葛亮骂死王朗.mp4'

# 参考源码解压
unzip -q -o .autocase/input/attachments/reference_repos.zip -d .reference

# 项目安装
python3 -m venv --clear .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -e '.[dev]'
.venv/bin/pip install 'faster-whisper>=1.0,<2'

# 静态检查与完整测试
.venv/bin/ruff check dubber tests scripts
.venv/bin/ruff format --check dubber tests scripts
node --check dubber/web/app.js
.venv/bin/python -m pytest -q

# 自动发现并列出样片
.venv/bin/python scripts/run_sample.py --list

# 样片提交到实际运行的 HTTP 服务
.venv/bin/python scripts/run_sample.py \
  --base-url http://127.0.0.1:8011 \
  --subtitle-mode soft \
  --output-dir runs/sample-hybrid \
  --skip-unfit --timeout 1800 --poll-interval 2

# 最终启动验证
bash scripts/start.sh
curl -sS http://127.0.0.1:8000/api/health
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/openapi.json
```

真实 ASR 通过 `FasterWhisperASRAdapter` 调用本地 `models/faster-whisper-base`，先对前 30 秒验证，再对完整音轨运行。完整结果保存在：

- `runs/real-asr/sample_30s_base.json`
- `runs/real-asr/sample_full_base.json`
- `runs/real-asr/sample_full.wav`

模型文件位于 `models/faster-whisper-base/`，约 142 MiB；该目录已被 `.gitignore` 排除，不应视为源码提交内容。

## 4. 测试结果

最终完整测试：

```text
39 passed in 44.47s
```

其中实际包括：

- 对齐器场景：正常、偏短、轻微超长、重译、重试上限、允许/禁止借音、真实静音数据、相邻紧贴、共享间隙、异常时间戳、30 段连续放置和实际区间校验。
- 断句与异常时间戳测试。
- 原子 JSON 并发写入、进程重启恢复、损坏状态备份恢复。
- 上传扩展/实际媒体/参数校验、健康检查、OpenAPI、任务隔离、Range 请求和下载。
- Mock 全链路 `box`、`blur`、`soft` 三种字幕模式，均实际生成并探测视频。
- 超长译文触发重译和重新 TTS、对齐失败报告、人工修改译文后从 TTS 恢复。
- 用户样片的真实 ffprobe 与 12 秒 FFmpeg 抽轨测试。
- 真实 Flite 英文合成测试（非 Mock）。

静态检查：

```text
Ruff: All checks passed!
36 files already formatted
node --check dubber/web/app.js: 通过
```

UI 还用 Chromium 146 headless 实际加载了初始页和已完成任务页，检查了上传区、配置、阶段列表、警告、日志、双播放器和下载入口。上传与任务执行由真实 HTTP API/脚本完成，未宣称做了完整浏览器自动化点击测试。

## 5. 样片真实运行结果

### 5.1 真实 ASR

完整 449.11 秒音轨：

- 耗时：31.79 秒（CPU，含模型加载）。
- 原始 ASR 片段：155 个。
- 经合并/断句后：73 句。
- 检测语言：`zh`，语言概率 1.0。
- 保留词级时间戳：是。

这证明 faster-whisper 适配链路在该样片上真实运行，不代表识别文本完全准确；样片为文言/快速对白，仍可能存在识别错字。

### 5.2 混合全链路任务

任务 ID：

`a5b629a722154695a5c72578d809dcfa`

任务目录：

`data/sample-hybrid/jobs/a5b629a722154695a5c72578d809dcfa/`

实际组合：

| 环节 | 实际提供方 | 真实性 |
|---|---|---|
| 媒体探测/抽轨/混音/封装 | ffprobe / FFmpeg | 真实执行 |
| ASR | faster-whisper `base`，CPU int8 | 真实模型 |
| 说话人分离 | `single` 单说话人降级 | 非 pyannote，未进行真实多说话人分离 |
| 翻译 | `mock` | 明确 Mock，不是真实机器翻译 |
| TTS | FFmpeg libflite `slt` | 真实本地英文合成，非克隆 |
| 人声/背景分离 | `mock` | 明确 Mock；`no_vocals` 为静音，未保留 BGM |
| 对齐与校验 | 确定性 gap-flow + 采样级混音 | 真实执行 |
| 字幕/软封装 | SRT/ASS + mov_text | 真实执行 |

处理统计：

- 73 句中：70 句 `placed`，3 句按显式 `skip_unfit=true` 策略 `skipped`。
- 22 句发生“精简译文 → 重新 TTS → 重新测量”，共 22 次重译。
- 12 句使用后向借音，合计约 6.210 秒；3 句使用前向借音，合计约 0.890 秒。
- 21 句发生变速，最高 1.25×。
- 最终英文语音总占用约 155.088 秒。
- 最终片段重叠数：0；越界片段：0。
- 最小实际相邻间隔约 0.105563 秒。
- 防重叠容差：1 ms；安全间隔渲染容差：25 ms。两处低于原 120 ms 安全间隔约 14.4 ms 的情况被明确写入警告，未静默忽略。

输出实测：

- 时长 449.110 秒；视频 H.264 852×480；音频 AAC 48 kHz 双声道；第三条流为 `mov_text` 英文字幕。
- 文件大小 48,824,043 字节（约 46.6 MiB）。
- `ffmpeg -v error -i output_dubbed.mp4 -f null -` 完整解码退出码 0。
- 独立区间排序检查：70 个放置片段无重叠，全部位于视频时长内。

### 5.3 可下载产物

- `runs/sample-hybrid/output_dubbed.mp4`
- `runs/sample-hybrid/output_en.srt`
- `runs/sample-hybrid/output_en.ass`
- `runs/sample-hybrid/timeline.json`
- `runs/sample-hybrid/report.json`
- `runs/sample-hybrid/output_probe.json`

**重要：该视频是“真实 ASR + 真实 Flite TTS + Mock 翻译 + Mock 分离”的流水线验收产物，不是语义准确的英文翻译成片，也没有保留真实背景音乐。** 其中英文为 Mock 翻译适配器生成的固定测试句，不能用于评价最终翻译质量、音色克隆或 BGM 保留效果。

## 6. 验收中发现并修复的问题

- 修复了任务状态在高频日志/阶段更新下的 JSON 读取竞争：状态写入改为唯一临时文件、fsync 和原子替换，读取增加有限重试及 `job.json.bak` 恢复。
- 修复了共享间隙容量计算中的循环变量误用，并加入回归测试。
- 修复了 `blur` 模式下 overlay 纵坐标表达式兼容性（改用 `main_h`）。
- 修复了 ffprobe 对无效媒体与“仅音频中间文件”的处理。
- 对 `atempo` 实际时长误差增加显式 25 ms 安全间隔容差；超过容差仍失败，1 ms 防重叠限制未放宽。

## 7. 尚未经过真实验证的环节

- 未调用真实翻译 LLM/云翻译，因此未验证上下文翻译质量、术语一致性和自然度。
- 未安装/运行 Demucs，未验证真实人声分离、背景音乐和环境音保留。
- 未运行 pyannote，未验证多说话人分离和不同说话人的参考音选择。
- 未安装/运行 F5-TTS 或 CosyVoice，未验证跨语言音色克隆、相似度或克隆失败后的自动回退质量。
- 未验证 OpenAI 兼容云端 ASR/TTS 的真实请求；只验证了适配器代码路径和 Mock/本地 Flite。
- 未在完整 449 秒样片上渲染 `box`/`blur`；两种模式已在 4 秒真实测试视频上完成 FFmpeg 端到端测试。完整样片使用 `soft`。
- 未进行 GPU、macOS、Windows、Docker 镜像实际构建或公网部署验证；当前环境没有 Docker。

## 8. 完成真实质量验收还需要

1. 一个可用的 OpenAI 兼容翻译端点/模型与凭证，或本地 LLM 服务。
2. 安装 Demucs 并允许首次下载权重；若需更好的 BGM 保留，还应人工试听分离结果。
3. 如需多说话人：安装 pyannote、配置 `HF_TOKEN` 并接受模型条款。
4. 如需克隆：安装 F5-TTS（或实现 CosyVoice/云克隆适配器）、准备权重和合法参考音，并确认参考文本与授权。
5. 对最终英文翻译、音色、语速、背景音乐和字幕遮挡进行人工试听/试看；必要时使用 GPU 提升处理速度。

## 9. 复现入口

```bash
bash scripts/install.sh
bash scripts/start.sh
bash scripts/test.sh
.venv/bin/python scripts/run_sample.py --list
```

完整配置、API 示例、译文 JSON 修改方式和续跑说明见 `README.md`。
