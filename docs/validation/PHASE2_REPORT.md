# 第二阶段执行与质量报告

执行日期：2026-11-26（UTC）
项目：AI-Video-Dubber-Web `0.2.0`
样片：`<workspace>/.autocase/input/attachments/4K修复-诸葛亮骂死王朗.mp4`

## 1. 基线核验

工作区没有 Git 元数据，因此使用源码树 SHA-256 作为版本标识：

- 第一阶段基线：`a6ab1b5ee608f9c1a2a1d4c872c4412cfa109dcdc0a1bcf9f4619565a9b9dd93`
- 第二阶段最终代码：`ab339c906a202f5bbf861e18d3127e83ffafece765047da74a49e5259ea50d43`
- 版本文件：`runs/phase2/baseline_version.json`、`runs/phase2/final_version.json`

重新运行第一阶段代码的结果：

```text
39 passed in 54.79s
0 failed, 0 skipped
```

基线实际 provider：

- ASR：真实 faster-whisper `base`。
- TTS：真实 Flite。
- 翻译：Mock。
- 分离：Mock，`no_vocals` 为静音。
- 说话人：`single` 降级，不是真实多说话人分离。

第一阶段样片任务参数为 `max_tempo=1.25`、`skip_unfit=true`、`subtitle_mode=soft`、`clone_voice=true` 但 Flite 不支持克隆；结果为 70 句放置、3 句跳过。旧报告对 Mock 边界的披露与代码基本一致，但缺少全片严格解码、真实 BGM 检查、逐句可校正能力和版本保留，不能作为第二阶段真实质量验收。

## 2. 本阶段核心修改

- 接入真实 Demucs 4.1.0 分离，并验证 `vocals.wav` 与非静音 `no_vocals.wav`。
- 接入真实豆包 OpenAI 兼容翻译，关闭推理输出后批量翻译 40 句；增加上下文窗口、术语表、结构化 ID 校验和超时/重试配置。
- ASR 增加 hotwords、初始提示词、前文条件和幻觉静音阈值配置；对 base 模型的样片输出进行对比。
- 新增逐句中文/英文/说话人编辑、原声与 TTS 试听、说话人参考音映射和自定义参考音上传。
- 新增单句/多句重译、重合成、仅全局重对齐；未选中的 TTS 复用，不重跑分离和 ASR。
- 新增 `versions/vNNN` 版本快照、旧视频移动归档、版本下载和 `_revNN` 新音频文件，避免覆盖旧成品。
- 新增协作式取消、worker 导入失败状态上报、Checkpoint 实际恢复测试。
- 新增全片严格解码、BGM 音量/长静音/时长分析、逐句质量指标和 `quality_report.json/.md`。
- 修复实际解码时长造成的毫秒级重叠：有界顺延并记录 `actual_shift_seconds`；越过安全边界仍失败。
- 修复跨修订重复累计 `actual_shift_seconds` 的统计问题。

## 3. 当前真实 provider matrix

最终真实样片任务 `f66739107cf84b21b7b2264f2643ff04`：

| 阶段 | 实际提供方 | 状态 | 说明 |
|---|---|---|---|
| 人声/背景分离 | Demucs `htdemucs` 4.1.0，CPU | `real` | 生成真实 vocals/no_vocals，背景轨非静音 |
| ASR | faster-whisper `base`，CPU int8 | `real` | 449 秒音频约 55 秒；保留词级时间戳 |
| 说话人分离 | `single` | `degraded` | 全部 `SPEAKER_00`，未宣称多说话人正确 |
| 翻译 | `doubao-seed-2-1-pro-260628`，OpenAI 兼容 | `real` | 40 句，无 Mock；使用上下文和术语表 |
| TTS | FFmpeg libflite `slt` | `real` | 普通英文 TTS，非克隆 |
| 音色克隆 | 未运行 | `disabled` | 配置显式 `clone_voice=false` |
| 对齐/混音 | deterministic gap-flow + FFmpeg | `real` | 全局重对齐、采样级放置、BGM 混音 |
| 参考音选择 | 未运行 | `not_run` | 克隆关闭；人工参考音映射 API 已可用 |

最终任务没有使用 Mock 翻译、Mock 分离、静音 TTS 或占位译文。

## 4. 真实端到端结果

原始样片经 ffprobe 确认为 449.110 秒、852×480、H.264 + 48 kHz 立体声 AAC。

真实流水线：

```text
原视频 → Demucs → faster-whisper → 语义断句 → 豆包上下文翻译
→ Flite TTS → 全局对齐/混音 → 软字幕封装 → 全片解码验证
```

初次真实运行在采样级混音时发现 `s0024` 实际结束时间比计划晚 6.375 ms，导致与 `s0025` 重叠。没有放宽 1 ms 防重叠断言，而是加入有界实际位置修正。恢复 align 后全片完成。

随后对 `s0039` 进行真实人工修订：

1. 将“王姿徒”改为“王司徒”，英文改为三次 `Minister Wang!`。
2. 新 TTS 2.975 秒，原槽位在 1.25× 后仍有 60 ms 缺口，任务按设计失败，旧成品保存在 `v001`。
3. 将英文自然精简为两次 `Minister Wang! Minister Wang!`，重新合成后时长 2.085 秒，修订版完成。
4. 哈希核对：只有 `s0039` 的 TTS 改变，其余 39 句 TTS 文件哈希完全不变。

最终统计（第二次修订后的当前版本）：

- 总句数：40。
- 成功放置：40。
- 失败：0。
- 跳过：0。
- 其他：0。
- 完整率：100%。
- 重叠：0。
- 截断：0。
- 越界：0。
- 最大变速：1.195736×；平均 1.012397×；P95 1.144955×。
- 超过 1.25×：0；超过 1.40×：0。
- 最终版本自动重译：0；初次真实运行自动重译：0。
- 人工修订：2 次；第一次因 60 ms 缺口失败，第二次成功。
- 前向借音：0 句 / 0 秒；后向借音：0 句 / 0 秒。
- 实际位置修正：1 句，6.375 ms。
- 最小实际相邻间隔：0 秒（相邻原句紧贴，不是重叠）。

媒体验证：

- 输出时长 449.110 秒，与源视频差 0 秒。
- 视频 H.264 852×480；AAC 48 kHz 双声道；`mov_text` 英文字幕流 1 条。
- 全片严格解码：`ffmpeg -v error -xerror -i output_dubbed.mp4 -f null -` 通过，耗时 6.97 秒；另一次独立解码也通过。
- BGM：存在，平均音量 -29.4 dB，峰值 -7.9 dB；时长 449.10932 秒，与视频差 -0.00068 秒。
- BGM 长静音/对白重叠：列出 70 个区间供复核；没有足够证据将其全部判定为“异常中断”，因此 `possible_bgm_interruptions=[]`，评估状态为 `inconclusive`。

质量门：`conditional`。技术硬校验全部通过，但说话人是单组降级，且克隆显式关闭，因此不宣称多说话人或音色克隆验收通过。

## 5. 最终产物路径

当前推荐版本（第二次修订）：

- `runs/phase2/sample-real-rev2/output_dubbed.mp4`
- `runs/phase2/sample-real-rev2/output_en.srt`
- `runs/phase2/sample-real-rev2/output_en.ass`
- `runs/phase2/sample-real-rev2/timeline.json`
- `runs/phase2/sample-real-rev2/report.json`
- `runs/phase2/sample-real-rev2/quality_report.json`
- `runs/phase2/sample-real-rev2/quality_report.md`
- `runs/phase2/sample-real-rev2/output_probe.json`
- `runs/phase2/sample-real-rev2/decode_validation.json`
- `runs/phase2/sample-real-rev2/background_analysis.json`

初次真实成片（未做 `s0039` 修订）保留在：

- `runs/phase2/sample-real/output_dubbed.mp4`
- `runs/phase2/sample-real/timeline.json`
- `runs/phase2/sample-real/quality_report.json`

任务目录：

`data/phase2/jobs/f66739107cf84b21b7b2264f2643ff04/`

其中 `versions/v001/` 保存第一次修订前的完整视频、字幕、时间轴和质量报告；`versions/v002/` 保存第二次修订前的失败状态。`tts/` 中 `_rev01`、`_rev02` 文件保留了修订音频。

## 6. 测试与干净环境

第二阶段最终完整回归：

```text
48 passed in 107.68s
0 failed, 0 skipped
```

新增/强化的验证包括：

- 多句连续超长、重译后仍超长、过度加速拒绝。
- 错误/重复说话人参考音审计。
- 单句真实局部重生成、其他 TTS 哈希不变、版本下载。
- 排队任务取消、中断状态恢复、从 Checkpoint 实际执行到完成。
- 实际解码时长 overrun 的有界修正、音轨与视频等长。
- 质量报告、BGM 分析、全片解码和干净环境安装。

静态检查：Ruff 全部通过，40 个文件格式检查通过，`node --check dubber/web/app.js` 通过。

干净环境验证：

- 新建 `/tmp/dubber-phase2-venv`，成功安装 `.[dev]` 并导入项目。
- 使用独立 `/tmp/dubber-phase2-clean-data` 在 8030 端口启动。
- 完成 Mock 上传、处理、下载和质量报告生成；任务 `2846a70edb9247f2b90bfcffe5ced5d9`。
- 该干净环境未安装 Demucs/faster-whisper；真实 AI 链路在原项目 venv 验证，精确依赖见 `runs/phase2/requirements-lock.txt`。

## 7. 文本抽查与未验收项

已对 10 句做**仅文本**的 ASR/英文对照检查，记录在 `runs/phase2/text_audit.json`。这不是真人听译，也不是主观自然度或音频完整性验收。

仍未完成：

- 真人逐句听译、配音自然度、情绪、响度和 BGM 主观听感验收。
- 真实多说话人分离、角色归属和不同说话人参考音正确性。
- F5-TTS/CosyVoice 跨语言音色克隆、相似度、授权参考音和克隆失败回退质量。
- 全片 `box`/`blur` 渲染；这两种模式只在自动化测试视频上真实执行，当前样片使用 `soft`。
- GPU、macOS、Windows、Docker 镜像实际构建和公网部署验证。

## 8. 复现

```bash
cd <workspace>
export DUBBER_CONFIG=examples/config.sanguo.yaml
export WHISPER_MODEL=<workspace>/models/faster-whisper-base
export TORCH_HOME=<workspace>/models/torch
export HF_ENDPOINT=https://hf-mirror.com
export OMP_NUM_THREADS=4
# VISION_API_KEY / VISION_BASE_URL / VISION_MODEL 从安全环境注入
.venv/bin/python -m dubber
```

服务为 `http://127.0.0.1:8020`。配置文件只保存环境变量引用，不保存密钥。扫描本阶段报告、配置和任务产物，未发现实际 API Key 值。

历史执行时该配置名为 `config.phase2.yaml`；上面的复现命令已改为当前仓库中的 `examples/config.sanguo.yaml`，不改变历史执行口径。

## 9. 下一阶段优先事项

优先解决**真实多说话人分离与参考音可靠性**：当前 `single` 降级使角色分组和克隆参考音都不可信。下一步应在样片上验证 pyannote 或其他可替换分离方案，加入人工角色合并/拆分、参考音试听和重叠区间审计，再进入音色克隆与主观自然度验收。
