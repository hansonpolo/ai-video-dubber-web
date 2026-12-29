# AI-Video-Dubber-Web

[![CI](https://github.com/hansonpolo/ai-video-dubber-web/actions/workflows/ci.yml/badge.svg)](https://github.com/hansonpolo/ai-video-dubber-web/actions/workflows/ci.yml)

一个可本地运行的“一拖即用”视频翻译与配音工作台，同时提供异步 HTTP API。默认流程是中文视频 → 英文配音；语言代码、提示词、适配器和字幕样式均可配置。

核心不是把若干模型简单串起来，而是围绕**真实 TTS 时长、原句时间槽、静音间隙、说话人参考音和最终音频区间**做确定性对齐。无法完整容纳的台词不会被截断，也不允许英文片段相互重叠。

> 当前版本：`0.2.0`，本地单进程工作台。默认配置不使用 Mock；Mock 只能通过 API 覆盖、环境变量或测试显式启用，并会出现在日志、UI 和 `report.json` 中。第二阶段新增逐句校对、局部重生成、历史版本、取消、说话人映射和量化质量报告。

## 第二阶段校对与质量验收

完成 ASR 后，可在 Web UI 的“校对 / 局部重生成”中：

- 修改中文识别结果、英文译文和每句 `speaker_id`。
- 试听单句原声、已生成 TTS，或打开/下载对应音频。
- 勾选一句或多句，执行“重译选中”“重合成选中”。
- 仅使用现有 TTS 执行全局重对齐，不重跑分离和 ASR。
- 为说话人选择已有参考音、填写参考文本，或上传新的参考音。
- 在“历史版本”中下载修订前的视频、字幕、时间轴和报告。

每次局部修订都会：

1. 将当前成品和 JSON 状态快照到 `versions/vNNN/`，并把旧视频/字幕移动到版本目录，避免被新渲染覆盖。
2. 只让选中的句子重新翻译/合成；未选中的句子复用原 TTS。
3. 使用带 `_revNN` 后缀的新 TTS/对齐音频，保留旧版本时间轴引用的音频。
4. 对全部句子重新执行间隙分配、防重叠检查、采样级音轨放置、混音、字幕和封装。
5. 重新生成 `report.json`、`quality_report.json` 和 `quality_report.md`。

对应 API：

```text
GET  /api/jobs/{job_id}/translations
GET  /api/jobs/{job_id}/speakers
PUT  /api/jobs/{job_id}/speakers
POST /api/jobs/{job_id}/references
GET  /api/jobs/{job_id}/segments/{segment_id}/audio?kind=source|tts|processed|reference
POST /api/jobs/{job_id}/revise
POST /api/jobs/{job_id}/cancel
GET  /api/jobs/{job_id}/versions
GET  /api/jobs/{job_id}/versions/{version}/artifacts/{artifact_key}
```

局部重生成请求示例：

```json
{
  "segments": [
    {
      "id": "s0002",
      "source_text": "人工校正后的中文。",
      "translation": "Manually corrected English line.",
      "speaker_id": "SPEAKER_00"
    }
  ],
  "regenerate_tts_ids": ["s0002"],
  "reason": "manual review"
}
```

若只需重新翻译选中句，传 `retranslate_ids`；若只按现有音频重新对齐，传 `{"align_only": true}`。直接修改 `translations.json` 的旧方式仍兼容，但建议使用 `/revise`，这样会自动创建版本并保留局部重生成语义。

取消是**协作式**的：排队任务可在 worker 启动前取消；运行中的任务会在阶段边界、逐句 TTS 和对齐循环的安全检查点停止。已经进入的外部 ASR/翻译请求或单个 FFmpeg 子进程可能需要执行结束后才响应取消。取消后保留 Checkpoint，可从建议阶段恢复。

第二阶段质量报告额外提供：

- `provider_matrix`：每个阶段是 `real`、`degraded`、`mock` 还是 `not_run`，以及 `voice_clone=used|disabled|unavailable_or_fallback`。
- `alignment_metrics`：总句数、放置/失败/跳过/其他、完整率、重叠、截断、越界、TTS 原始时长、最终时长、变速分布、重译率、前后借音和逐句明细。
- `media_validation`：全片严格解码、音/字幕流、源/输出时长差、SRT、BGM 音量与长静音、可能的 BGM 中断区间。
- `quality_limitations`：未做真人听译、主观自然度、克隆相似度或多说话人正确性验收等限制。
- `reproducibility`：任务 ID、源视频 SHA-256、参数、模型元数据、环境、启动命令和源码 SHA-256。

验收等级：

- `pass`：无失败/跳过/重叠/截断，解码和时长校验通过，且没有 Mock、BGM 缺失或降级警告。
- `conditional`：技术硬校验通过，但存在跳过、Mock、BGM 缺失、单说话人降级或未使用克隆等情况，需要人工复核。
- `fail`：存在失败句、重叠、疑似截断、全片解码失败或明显时长不一致。

**大量跳过不会被视为完整成功。** 跳过句会同时从英文音频和字幕中缺席，必须在 UI 中修订并重新生成。

## 功能一览

- 拖拽/选择上传，校验扩展名、ffprobe 实际媒体、文件大小和时长。
- 后台线程执行长任务，HTTP 请求不等待视频处理；任务状态、阶段进度和日志持久化。
- 每阶段 Checkpoint；进程重启后标记中断，可从建议阶段或指定阶段续跑。
- Demucs 人声/背景分离适配器；失败时不会把完整原音轨静默当成纯 BGM。
- faster-whisper 或 OpenAI 兼容 ASR；保留词级时间戳（取决于提供方）。
- 碎片合并、长句按标点/词边界/停顿拆分、异常时间戳清理和重叠修正。
- 单说话人降级或 pyannote 说话人分离；按“时长、置信度、与其他说话人重叠”选择参考音。
- 带前后文、时间槽和时长预算的结构化 JSON 翻译；校验 ID、字段和非空文本，有限重试。
- 统一 TTS 接口：真实本地 Flite、在线 Edge 神经 TTS、OpenAI 兼容 TTS、可选 F5-TTS 零样本克隆、明确标记的 MockTTS。
- 超长时先精简译文、重新合成和测量；支持有限变速、左右静音间隙借用和安全间隔。
- 采样级放置、1 ms 重叠容差校验、完整音频越界检查；绝不通过切掉句尾来“对齐”。
- 英文 SRT、可选 ASS/双语 SRT；`box`、`blur`、`soft` 三种字幕模式。
- 原视频/结果视频在线播放、视频/字幕/时间轴/报告下载、译文表格编辑和从 TTS 续跑。
- 任务目录隔离、任务 ID 校验、产物白名单、安全路径解析、日志脱敏和上传大小限制。

## 快速启动

### 1. 系统依赖

必需：

- Python 3.10+
- FFmpeg 与 ffprobe，且 FFmpeg 建议包含 `libass`、`libx264`、`alimiter`、`loudnorm`、`silencedetect`
- 字体；渲染中文双语字幕时需要 CJK 字体

Ubuntu/Debian 示例：

```bash
sudo apt-get update
sudo apt-get install -y python3.10-venv ffmpeg fonts-noto-cjk fontconfig
ffmpeg -version
ffprobe -version
```

macOS（Homebrew）示例：

```bash
brew install python@3.10 ffmpeg fontconfig
```

### 2. 安装 Python 项目

```bash
git clone https://github.com/hansonpolo/ai-video-dubber-web.git
cd ai-video-dubber-web
bash scripts/install.sh
```

也可以手动执行：

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e .
```

基础安装包含 FastAPI、HTTP 客户端、NumPy、配置和测试所需的最小依赖。Demucs、faster-whisper、pyannote、F5-TTS 较重，按需要安装：

```bash
.venv/bin/pip install -e '.[asr]'          # faster-whisper
.venv/bin/pip install -e '.[separation]'   # Demucs + PyTorch
.venv/bin/pip install -e '.[diarization]'  # pyannote.audio
.venv/bin/pip install -e '.[cloning]'      # F5-TTS
.venv/bin/pip install -e '.[edge]'         # Edge 在线神经 TTS（需联网）
# 或本地 ASR + 分离：
.venv/bin/pip install -e '.[local-ai]'
# 常用组合（本地 ASR + 分离 + Edge TTS）：
.venv/bin/pip install -e '.[asr,separation,edge]'
```

`WHISPER_MODEL` 既可以是模型名，也可以是已下载的本地模型目录。若 Hugging Face Python 客户端网络不可达，但镜像可访问，可设置 `HF_ENDPOINT=https://hf-mirror.com`，或用 `curl` 下载 `config.json`、`model.bin`、`tokenizer.json`、`vocabulary.txt` 到本地目录后把 `WHISPER_MODEL` 指向该目录。

这些可选依赖和模型权重不会在基础安装时自动下载。

### 3. 配置凭证

```bash
cp .env.example .env
# 编辑 .env，只填写需要的提供方；不要提交 .env
```

OpenAI 兼容协议的默认变量名是 `OPENAI_API_KEY`。也可以使用任意兼容服务，只需修改 `OPENAI_BASE_URL`、模型名和 `config.yaml` 中的 `api_key_env`。本项目不把业务流程绑定到某一家供应商。

如果使用无需鉴权的本地兼容服务，可将 `api_key_env` 设为空字符串；健康检查会把 `localhost`/`127.0.0.1` 视为可配置本地端点。

### 4. 启动

先在项目目录自检。已激活虚拟环境时可直接用 `python -m dubber doctor`。

```bash
.venv/bin/python -m dubber doctor
bash scripts/start.sh
```

自检会检查 FFmpeg、ffprobe、libflite、中文字体、数据目录、监听端口和配置的适配器。
默认不联网，也不加载模型。需要测试 Edge TTS 时，加 `--online` 获取音色列表，不会合成语音。
`[FAIL]` 表示检查失败，命令以非零状态退出。`[WARN]` 提示可选功能受限或版本偏旧，请按需处理。
例如，本项目曾验证 FFmpeg 和 ffprobe 4.4.2，低于 4.4 时会提示升级。

打开：

- Web UI：<http://127.0.0.1:8000>
- OpenAPI：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/api/health>

也可以直接运行：

```bash
.venv/bin/python -m dubber
```

默认只监听 `127.0.0.1`。如确需局域网访问，请自行增加鉴权、TLS 和网络访问控制；不要把此版本直接暴露到公网。

### 5. 第一次使用

1. 拖入视频。
2. 选择目标语言、是否克隆、最大变速比和原字幕处理方式。
3. 如需调整间隙、字体、遮罩、降级策略或指定适配器，展开“高级对齐、画面与降级策略”。
4. 点击“开始处理”。
5. 在任务面板查看真实阶段进度和日志；完成后播放原视频/结果视频并下载产物。

如果缺少真实 ASR/翻译/分离依赖，健康面板会明确提示。此时任务会在对应阶段失败，而不是悄悄生成伪造结果。仅用于演示时，可在高级设置中显式选择 `mock` 适配器。

## 最小可用配置选择

推荐的真实本地/云端组合：

| 能力 | 最小真实方案 | 说明 |
|---|---|---|
| 分离 | Demucs `htdemucs` | 需安装 `.[separation]`；首次运行下载权重 |
| ASR | faster-whisper `base`/`small` | 需安装 `.[asr]`；`base` 更省资源，`small` 通常更准确 |
| 说话人 | `single` 降级 | 默认；所有台词使用同一说话人参考音 |
| 翻译 | 任意 OpenAI 兼容 Chat Completions | 需要结构化 JSON 能力；无 Key 时任务会明确失败 |
| TTS（离线） | FFmpeg libflite | 真实本地英文普通 TTS，不支持克隆；要求 FFmpeg 带 `libflite` |
| TTS（联网） | Edge `edge-tts` | 需安装 `.[edge]`；标准神经音色，不支持克隆 |
| 克隆 | F5-TTS | 可选；需要参考音文本、依赖和模型权重，实际效果需样片验收 |

只配置翻译 API，不安装本地 ASR/分离时，也可以把 ASR/分离切换到其他已实现的兼容适配器或显式 Mock。当前版本没有实现云端 Demucs 专用协议；新增提供方应实现 `dubber/adapters/base.py` 中的接口并注册。

## 配置

默认配置位于 `config.yaml`，可通过 `DUBBER_CONFIG=/path/to/config.yaml` 指定覆盖文件。环境变量优先级高于 YAML。`.env` 只从项目根目录或当前工作目录加载，且不会覆盖已经存在的环境变量。

常用环境变量：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `DUBBER_HOST` / `DUBBER_PORT` | `127.0.0.1` / `8000` | 监听地址和端口 |
| `DUBBER_DATA_DIR` | `data` | 任务、上传和缓存目录；相对路径以启动工作目录为基准（`scripts/start.sh` 会先切到项目根） |
| `DUBBER_MAX_UPLOAD_MB` | `2048` | 单文件大小上限 |
| `DUBBER_MAX_DURATION_SECONDS` | `7200` | 媒体时长上限 |
| `DUBBER_MAX_CONCURRENT_JOBS` | `1` | 本地后台工作线程数；CPU/GPU 任务建议保持 1 |
| `DUBBER_MIN_FREE_DISK_MB` | `512` | 每阶段前检查的最小剩余磁盘 |
| `DUBBER_SEPARATION_PROVIDER` | `demucs` | `demucs` / `none` / `mock` |
| `DUBBER_ASR_PROVIDER` | `faster_whisper` | `faster_whisper` / `openai_compatible` / `mock` |
| `DUBBER_DIARIZATION_PROVIDER` | `single` | `single` / `pyannote` |
| `DUBBER_TRANSLATION_PROVIDER` | `openai_compatible` | `openai_compatible` / `mock` |
| `DUBBER_TTS_PROVIDER` | `flite` | `flite` / `edge` / `openai_compatible` / `f5_tts` / `mock` |
| `DUBBER_TTS_FALLBACK_PROVIDER` | `flite` | 主 TTS 失败时的显式普通 TTS 降级；设为空可关闭 |
| `DUBBER_ALLOW_DEGRADED_AUDIO` | `false` | 允许 `none` 分离适配器保留完整原音轨 |
| `DUBBER_MOCK_FIXTURE` | 未设置 | Mock ASR/翻译使用的服务端 JSON Fixture，不接受客户端任意路径 |
| `WHISPER_MODEL` / `WHISPER_DEVICE` | `base` / `cpu` | faster-whisper 模型和设备 |
| `DEMUCS_MODEL` | `htdemucs` | Demucs 模型 |
| `F5_TTS_MODEL` / `F5_TTS_DEVICE` | `F5TTS_v1_Base` / `cpu` | F5-TTS 模型和设备 |
| `HF_TOKEN` | 未设置 | pyannote 访问令牌；还需在模型页面接受使用条款 |

API Key 只从 `OPENAI_API_KEY` 等环境变量或被忽略的 `.env` 读取。健康检查只返回“是否已配置”的布尔值，不返回密钥。

### 真实链路配置档

`examples/` 下提供两份可直接使用的配置档，二者都不写入任何密钥，只引用环境变量：

- `examples/config.edge.yaml`：通用档，本地 faster-whisper + Demucs + OpenAI 兼容翻译 + Edge 在线神经 TTS。
- `examples/config.sanguo.yaml`：三国片段的样片档，术语和热词针对该片调过；换片时请替换或清空。

```bash
export DUBBER_CONFIG=examples/config.edge.yaml
export OPENAI_API_KEY='<from your secret store>'
export OPENAI_BASE_URL='https://your-openai-compatible-endpoint/v1'
export TRANSLATION_MODEL='your-text-model'
bash scripts/start.sh
```

使用 `examples/config.sanguo.yaml` 时，该档引用 `${VISION_BASE_URL}`、`${VISION_MODEL}` 等环境变量；它们只是引用，不会把实际端点或密钥写入配置：

```bash
export DUBBER_CONFIG=examples/config.sanguo.yaml
export WHISPER_MODEL=/absolute/path/to/models/faster-whisper-base
export TORCH_HOME=/absolute/path/to/models/torch
export HF_ENDPOINT=https://hf-mirror.com   # 仅在直连 Hugging Face 不可用时使用
export OMP_NUM_THREADS=4
export VISION_API_KEY='<from your secret store>'
export VISION_BASE_URL='https://your-openai-compatible-endpoint/v1/chat/completions'
export VISION_MODEL='your-text-model'
bash scripts/start.sh
```

如果改用 `OPENAI_*` 变量，需要同时把该档中的 `api_key_env` 改为 `OPENAI_API_KEY`。`disable_thinking` 只对支持 `thinking={"type":"disabled"}` 的网关开启；若网关返回参数错误，适配器会自动去掉该字段重试。

Edge TTS 的音色、语速、音量和备用音色在配置档的 `adapters.edge` 下设置，例如 `voice: en-US-GuyNeural`。它是标准神经音色，不是声音克隆；`clone_voice: true` 时该适配器会明确报告不支持克隆，而不会伪装成克隆结果。

`examples/config.sanguo.yaml` 中的 `hotwords` 和 `terminology` 是样片相关的可编辑配置，不是业务代码常量。处理其他影片时应替换为该片的人名、地名和术语，或清空以避免偏置。

### 音色克隆的能力边界

**`clone_voice` 默认为 `false`**，Web 表单中的「音色克隆」也不预选。原因是：默认承诺克隆是不诚实的——五个 TTS 适配器里只有 `f5_tts` 声明支持克隆，而它尚未做过真实样片验收。

| 适配器 | 支持克隆 | 备注 |
|---|---|---|
| `flite` | 否 | 本地普通音色 |
| `edge` | 否 | 在线神经音色，非克隆 |
| `openai_compatible` | 否 | 非克隆 |
| `f5_tts` | 是 | 需要额外安装依赖与权重；**未验收**，UI 标注「未验收」 |
| `mock` | 否 | 仅用于流程测试 |

若主动勾选克隆而当前适配器不支持，UI 会在提交前提示改用标准音色，流水线继续出片并在质量报告中把 `voice_clone.status` 记为 `unavailable_or_fallback`，不会伪装成克隆结果。要真正使用克隆，需要为 `f5_tts` 安装依赖与权重，并只使用已获说话人明确授权的参考音频。

- `separation_provider=none` 且 `allow_degraded_audio=false`：分离阶段失败并给出安装/降级提示。
- `separation_provider=none` 且 `allow_degraded_audio=true`：`vocals.wav` 与 `no_vocals.wav` 都来自完整原混音。最终英文会叠加在可能仍含中文人声的原音轨上；UI、日志和报告均有显著警告。
- `separation_provider=mock`：人声是未分离的源音，背景为静音；只用于测试，不用于验收真实背景声保留。
- `diarization_provider=pyannote` 不可用：记录原因后显式回退到 `single`，所有说话人共用一个参考音。
- TTS 主提供方不支持克隆：使用同一提供方的普通音色并记录警告；主 TTS 失败时可切换配置的普通 TTS fallback，克隆不会伪装成成功。

## API 使用

### 健康检查

```bash
curl -s http://127.0.0.1:8000/api/health | python -m json.tool
```

### 创建任务

`options` 是 JSON 字符串；省略的字段使用服务端默认值。

```bash
curl -X POST http://127.0.0.1:8000/api/jobs \
  -F 'file=@/path/to/video.mp4' \
  -F 'options={"target_language":"en","clone_voice":true,"max_tempo":1.25,"subtitle_mode":"box"}'
```

返回 `202`：

```json
{
  "job_id": "32位十六进制ID",
  "status": "queued",
  "status_url": "/api/jobs/<job_id>"
}
```

### 轮询状态与增量日志

```bash
curl -s 'http://127.0.0.1:8000/api/jobs/<job_id>?after=0'
```

响应包含 `status`、`stage`、`stage_label`、`progress`、`logs`、`next_log_cursor`、`error`、`warnings`、`checkpoints`、`stages` 和 `artifacts`。下次请求把 `after` 设为 `next_log_cursor`。

### 查询结果与下载

```bash
curl -s http://127.0.0.1:8000/api/jobs/<job_id>/result
curl -OJ 'http://127.0.0.1:8000/api/jobs/<job_id>/artifacts/video?download=true'
curl -OJ 'http://127.0.0.1:8000/api/jobs/<job_id>/artifacts/subtitles?download=true'
curl -OJ 'http://127.0.0.1:8000/api/jobs/<job_id>/artifacts/timeline?download=true'
curl -OJ 'http://127.0.0.1:8000/api/jobs/<job_id>/artifacts/report?download=true'
```

产物键：`video`、`subtitles`、`ass`、`bilingual_subtitles`、`timeline`、`report`、`translations`。`source` 仅用于原视频播放。下载路径经过任务目录和白名单校验，不接受任意文件路径。

### 修改译文并从 TTS 续跑

```bash
# 读取当前译文
curl -s http://127.0.0.1:8000/api/jobs/<job_id>/translations > translations.json

# 提交列表形式的修改（也支持 {"translations":{"s0001":"..."}}）
curl -X PUT http://127.0.0.1:8000/api/jobs/<job_id>/translations \
  -H 'Content-Type: application/json' \
  -d '{"translations":[{"id":"s0001","translation":"Edited English line."}]}'

# 从 TTS 阶段恢复；分离、ASR、说话人和参考音不会重跑
curl -X POST http://127.0.0.1:8000/api/jobs/<job_id>/resume \
  -H 'Content-Type: application/json' \
  -d '{"from_stage":"tts"}'
```

也可以直接编辑 `data/jobs/<job_id>/translations.json`，再调用 resume API。规范格式：

```json
{
  "schema_version": 1,
  "target_language": "en",
  "segments": [
    {
      "id": "s0001",
      "source_text": "中文原文",
      "translation": "Edited English line.",
      "start": 1.2,
      "end": 3.8,
      "speaker_id": "SPEAKER_00"
    }
  ]
}
```

注意：直接改文件后应显式从 `tts` 恢复；若从 `align` 恢复，会继续使用已有 TTS 音频。TTS 缓存键包含译文、目标语言、提供方配置、参考音和参考文本，因此未修改行可复用，修改行会重新合成。

### 从其他阶段恢复

```bash
curl -X POST http://127.0.0.1:8000/api/jobs/<job_id>/resume \
  -H 'Content-Type: application/json' \
  -d '{"from_stage":"align"}'
```

可用阶段：`extract`、`separate`、`asr`、`references`、`translate`、`tts`、`align`、`mix`、`subtitles`、`render`、`report`。从较早阶段恢复会使下游 Checkpoint 和最终产物失效，但不会删除原视频、ffprobe 信息和任务日志。

### 命令行提交

服务启动后，可在另一个终端：

```bash
.venv/bin/python scripts/submit_job.py /path/to/video.mp4 \
  --subtitle-mode box \
  --output-dir runs/my-job

# 显式 Mock 演示（服务端仍需配置 Mock ASR Fixture 或使用自动单句 Fixture）
.venv/bin/python scripts/submit_job.py /path/to/video.mp4 --mock --subtitle-mode soft
```

## 处理流水线与 Checkpoint

| 阶段 | 主要落盘文件 | 说明 |
|---|---|---|
| `probe` | `probe.json`、`environment.json` | 实际媒体信息、FFmpeg/Python 环境 |
| `extract` | `source.wav` | 44.1 kHz 立体声 PCM |
| `separate` | `separation.json`、`separated/` | `vocals.wav`、`no_vocals.wav`、提供方版本/参数/警告 |
| `asr` | `segments.json` | 句级/词级时间戳、原文、说话人、断句警告 |
| `references` | `references.json`、`references/` | 每说话人参考音、起止时间、参考文本 |
| `translate` | `translations.json` | 可人工编辑的结构化译文 |
| `tts` | `tts.json`、`tts/`、`tts_cache.json` | 原始合成音频、实测时长、采样率、提供方元数据 |
| `align` | `timeline.json`、`aligned/`、`dubbed_vocals.wav`、`silence.json` | 最终位置、变速、借音、重试、校验 |
| `mix` | `mixed_audio.wav`、`mix.json` | 英文人声 + 背景、响度和限幅 |
| `subtitles` | `output_en.srt`、`output_en.ass`、可选双语 SRT | 与最终音频区间一致 |
| `render` | `output_dubbed.mp4`、`output_probe.json` | 软字幕封装或遮罩/模糊烧录 |
| `report` | `report.json` | 实际适配器、参数、警告、失败片段、输出和校验 |

任务状态写入 `job.json`，采用临时文件 + 原子替换；完整日志同时写入 `job.log`。服务重启时，`queued/running` 任务会变为 `interrupted`，不会伪装仍在运行。点击“从检查点继续”即可恢复。

## 时间轴对齐保证

对齐器位于 `dubber/alignment.py`，是无模型依赖的确定性模块：

1. 原句 `[start, end]` 是默认时间槽。
2. TTS 短于时间槽：从原 `start` 放置，不刻意放慢填满。
3. 略长且 `raw_duration / slot_duration <= max_tempo`：使用刚好能填满槽的变速比，避免无谓的最大倍速。
4. 超过最大常规变速：先按最大变速计算最小输出时长，再申请左右间隙。
5. 间隙分配建模为带容量的流网络：每句的需求受左右可用静音和最大借音限制，相邻两句共享的间隙有总容量约束。
6. 内部间隙满足 `left_borrow + right_borrow + gap_safety <= original_gap`；没有静音检测数据时默认不借用。
7. 仍无法容纳：返回 `needs_retranslation`，由流水线精简译文、重新合成并重新测量；达到重试上限后为 `failed`。
8. 只有用户显式设置 `skip_unfit=true` 时才跳过无法对齐的句子，并在时间轴/报告中标记 `skipped`。
9. 处理后的音频统一解码到 48 kHz 立体声，按采样位置叠加；若实际音频会导致重叠、越界或截断，任务失败而不是强行混音。
10. 最终使用 1 ms 容差检查任意相邻片段；`timeline.json` 保存实际 `final_start/final_end`、`tempo`、`borrow_before/after`、`retries`、警告和错误。

默认 `max_tempo=1.25`，可配置到 `1.0–2.0`。`atempo` 链会自动处理大于 2 的倍率，但本项目常规配置不建议超过 1.25–1.4，以免影响自然度。

## 字幕模式与限制

- `box`：在底部按视频高度比例绘制半透明黑底，再烧录 ASS 英文（或双语）字幕。
- `blur`：只模糊底部指定比例区域，再烧录字幕。
- `soft`：复制原视频流，替换 AAC 音轨，并封装 `mov_text` 软英文字幕；同时保留独立 SRT/ASS。

字号、边距和遮罩比例以 480p 为基准按视频高度缩放；也可在高级设置中调整。字体可填 fontconfig 字体族，或服务器上的 `.ttf/.otf/.ttc` 路径。显式字体文件会复制到任务 `fonts/` 并通过 `fontsdir` 提供给 libass。

**固定底部遮罩/模糊不能保证消除所有位置的原中文硬字幕。** 如果原字幕位于顶部、中部、竖排或多处，仍可能残留。需要完全去除时，应使用专门的字幕检测/修复/inpainting 流程；本版本未实现全画面文字擦除。

## 输出文件

成功任务至少包含：

- `output_dubbed.mp4`
- `output_en.srt`
- `timeline.json`
- `report.json`

通常还包含 `output_en.ass`、`mixed_audio.wav`、`dubbed_vocals.wav`、`tts/`、`aligned/`、`segments.json`、`translations.json` 和检查点文件。失败任务保留 `job.json`、`job.log`、`error`、已完成阶段产物，以及在对齐失败时已写出的 `timeline.json` 和 `report.json`。

`timeline.json` 的每句包含原始 ID、说话人、原文、译文、参考音、原始 TTS 路径/时长/采样率、处理后音频、最终实际位置、变速、借音、重试、提供方、Mock 标记、警告和错误。

## 样片验证

本仓库不附带样片视频和产物。可用自动发现脚本列出本地候选，不把具体文件名写进业务逻辑：

```bash
.venv/bin/python scripts/run_sample.py --list
```

历史验证记录见 `docs/validation/`，其中的示例路径已脱敏。记录里标注为 Mock 的环节不应视为通过真实样片验收。

## 测试

安装开发依赖并运行：

```bash
.venv/bin/pip install -e '.[dev]'
bash scripts/test.sh
# 或
.venv/bin/python -m pytest -q
```

测试覆盖：

- 正常、偏短、轻微超长、需要重译、禁止/允许借音、真实静音数据、相邻紧贴、共享间隙、异常时间戳、多段连续放置和实际重叠检测。
- 上传扩展/实际媒体/参数校验、健康检查、OpenAPI、任务隔离、Range 播放和产物下载。
- Mock 全链路及 `box`/`blur`/`soft` 三种渲染。
- 超长译文触发重译、重新 TTS、失败报告、人工修改译文和从 TTS 恢复。
- 并发状态写入、进程重启/从 Checkpoint 实际恢复和损坏状态备份恢复。
- 用户样片的真实 ffprobe/FFmpeg 抽轨，以及真实 Flite 合成。
- Edge TTS 适配器的离线单元测试：未安装、音色回退、空文件、元数据与注册表。
- 多句连续超长、重译后仍超长、错误说话人参考音、单句真实局部重生成与版本下载、排队任务取消和音轨时长一致性。

当前结果（Windows 11、Python 3.11，含 Edge TTS 适配器）：`54 passed, 2 skipped`，`ruff check dubber tests` 通过。两处 skip 分别是 FFmpeg 未带 `libflite` 和未提供样片，需用 `-m real_tts` 或 `DUBBER_SAMPLE_VIDEO=... -m sample` 单独运行。历史 Linux 记录为 `48 passed in 107.68s`，当时尚未包含 Edge 适配器。样片、局部修订和质量指标见 [docs/validation/PHASE2_REPORT.md](docs/validation/PHASE2_REPORT.md)，第一阶段记录见 [docs/validation/EXECUTION_REPORT.md](docs/validation/EXECUTION_REPORT.md)。

使用真实样片的可选测试：

```bash
DUBBER_SAMPLE_VIDEO='/path/to/sample.mp4' \
  .venv/bin/python -m pytest -m sample -q
```

样片测试默认跳过，避免让普通测试依赖用户附件和大型模型。

## 资源消耗与运行建议

- 基础 Web/FFmpeg 链路主要消耗 CPU、内存和磁盘；视频重编码成本取决于分辨率、时长和 `libx264` 预设。
- faster-whisper `base` CPU 可作为无 GPU 的起点；`small`/`medium` 更准确但更慢、更占内存。
- Demucs 与 F5-TTS 会显著增加内存/显存需求；首次运行还可能下载权重。无 GPU 时不要同时运行多个任务。
- 每个任务保留分离音频、逐句 TTS、变速音频和中间视频以支持续跑，磁盘占用可能明显大于原视频。定期清理不再需要的 `data/jobs/<id>` 或整个 `data/`；本版本不会自动删除任务。
- 上传先写入 `data/uploads`，成功后原子移动到任务目录；无效上传会删除临时文件。进程被强杀时可能留下临时文件，可定期清理 `data/uploads`。

## 常见问题

**任务在 ASR 阶段提示 faster-whisper 未安装**

安装 `.[asr]`，或把 `asr_provider` 改为已配置的 `openai_compatible`；测试时可显式使用 `mock`。

**Demucs 失败后为什么不直接使用原音轨当 BGM？**

因为完整原音轨仍含中文人声，直接作为 `no_vocals` 会造成“背景声里仍有中文”，并可能与英文叠加。项目默认中止；只有显式开启 `allow_degraded_audio` 才保留完整混音并持续警告。

**为什么某一句失败而不是自动加快到听不清？**

常规变速有上限，间隙也受相邻句子和安全间隔约束。继续加速或切掉句尾会损害可懂度并可能重叠。请精简译文、提高可接受的变速/借音范围、人工修改后从 TTS 续跑，或显式启用跳过策略。

**为什么不能从 `align` 阶段得到修改译文后的新配音？**

`align` 使用已有 `tts.json` 和音频。修改译文后应从 `tts` 恢复，让缓存键变化的行重新合成。

**为什么字幕仍能看到中文？**

固定底部遮罩/模糊只处理底部区域，无法保证覆盖原视频所有硬字幕位置。详见“字幕模式与限制”。

**为什么健康检查显示 Mock 或“未就绪”？**

健康检查只探测本地包、可执行文件和凭证是否存在，不会下载模型或发起收费请求。`available=true` 也不代表模型已完成一次真实推理验收。

**服务重启后任务还能继续吗？**

已完成阶段和逐句 TTS 缓存仍在。重启会把活动任务标记为 `interrupted`，点击“从检查点继续”即可；正在执行的 FFmpeg/模型子进程是否随父进程退出取决于部署方式，必要时应清理残留进程。

## 已知限制

- 当前是单进程本地 MVP，没有 Redis/Celery、分布式 worker、用户系统、计费或权限管理。
- 默认说话人方案是单说话人降级；pyannote 适配存在，但未在本环境进行真实多说话人验收。
- 语义断句主要依据标点、词级时间戳、停顿和长度启发式，并未在每次断句时调用 LLM。
- F5-TTS 适配器已实现，但本环境未安装其依赖/权重，不能宣称克隆链路已真实运行；CosyVoice 仅作为参考，未提供适配器。
- 声音克隆仅可用于已获得说话人明确授权的音频；用户需自行确认肖像、声音、隐私和平台条款，本项目不提供授权验证或免责保证。
- 未实现全画面硬字幕检测、擦除或 inpainting。
- 支持协作式取消：正在执行的外部模型请求或 FFmpeg 子进程可能不会立即停止。未实现自动任务清理、分布式锁和跨机器共享存储。
- 已验证：Linux 下的完整流水线与 449 秒样片成片；Windows 下的服务启动、Web UI 与 Edge TTS 单句冒烟。未验证：GPU、macOS、Docker 实际构建和多说话人真实样片。
- 翻译质量、克隆相似度、歌声/环境声保留和最终自然度必须用目标样片人工试听；自动测试只证明流程和时间轴约束。

## 目录结构

```text
dubber/
  api.py                 # FastAPI 路由、上传校验、安全下载
  jobs.py                # 持久化状态、日志、锁、恢复、译文编辑
  pipeline.py            # 阶段编排、重译/TTS 循环、续跑
  alignment.py           # 确定性间隙分配与防重叠校验
  audio.py               # 采样级音轨放置
  media.py               # ffprobe/FFmpeg、静音检测、混音、渲染
  segmentation.py        # 断句、合并、拆分、异常时间戳处理
  references.py          # 说话人参考音选择
  subtitles.py           # SRT/ASS、字体和字幕样式
  reporting.py           # report.json
  adapters/
    base.py              # 适配器接口
    asr.py               # faster-whisper / OpenAI 兼容
    diarization.py       # single / pyannote
    translation.py       # OpenAI 兼容结构化翻译 / Mock
    tts.py               # Flite / Edge / OpenAI 兼容 / F5-TTS / Mock
    separation.py        # Demucs
    mock.py              # 明确标记的测试适配器与降级分离
    registry.py          # 注册、健康状态和提供方发现
  web/                   # 原生 Web UI
tests/                   # 对齐、API、Mock E2E、失败恢复测试
scripts/                 # 安装、启动、测试、提交和样片发现
docs/validation/         # 历史执行记录（路径已脱敏，含 Mock/真实边界）
config.yaml              # 非秘密默认配置
.env.example             # 仅变量名和占位符
examples/                # 通用与样片配置档，均不含密钥
```

## 许可证

本项目以 Apache License 2.0 发布，见 [LICENSE](LICENSE)。

第三方参考来源和许可证注意事项见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
