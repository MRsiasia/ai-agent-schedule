# 智慧型個人行程與多目標排程規劃輔助系統

人工智慧代理人原理與實務 · 期末專案

系統協助學生在上課、打工和專題任務之間檢查排程。它能查詢指定日期的模擬行事曆、核算通勤或工時限制，以及追蹤上游任務延誤是否會讓後續任務錯過死線。需要寫入模擬行事曆時，Agent 先展示提案，再等待使用者核准。

[專案規劃文件](documents/HW4_Project_Planning.pdf) · [技術文件](documents/HW4_Technical_Report.pdf) · [自我評估報告](documents/HW4_Self_Evaluation.pdf) · [期末實測紀錄](logs/hw4/)

## 用 Podman 驗收

需要 Podman 4.9 以上與一般網路連線。Windows、macOS 若使用 Podman Machine，先用 `podman machine list` 檢查狀態。首次設定執行 `podman machine init`，之後以 `podman machine start` 啟動。以下指令使用固定摘要的 Python 3.11 多架構基礎映像與鎖定套件版本。

```bash
git clone --depth 1 --branch hw4 https://github.com/MRsiasia/ai-agent-schedule.git
cd ai-agent-schedule
podman build -t schedule-agent:hw4 .
podman run --rm --network=none schedule-agent:hw4 python -m pytest -q
podman run --rm --network=none schedule-agent:hw4 python -m src.cli impact --task DEV --delay 60 --version dag_v1
podman run --rm --network=none schedule-agent:hw4 python -m evaluation.final --repeats 3
```

`impact` 範例的工具狀態為 `OK`，QA、REPORT 的死線裕量分別為 **−25 分**與 **−20 分**，REPORT 的控制路徑為 `DEV → QA → REPORT`。這組命令使用映像內的示範資料與確定性規則，可在無模型連線時執行。各平台的建置、CLI、測試與模型驗證範圍以實際紀錄為準。 [實測紀錄](logs/hw4/)

如需匯出全部期末評估產物，可保留一個執行完畢的命名容器，再用 `podman cp` 複製。

```bash
podman run --name schedule-hw4-evaluation --network=none schedule-agent:hw4 python -m evaluation.final --repeats 3 --output storage/evaluation/hw4
podman cp schedule-hw4-evaluation:/app/storage/evaluation/hw4 ./hw4-results
podman rm schedule-hw4-evaluation
```

Linux amd64 的 rootless Podman 5.4.2 已完成映像建置、25 項單元測試、固定參數 CLI、60 筆期末案例與真實 Ollama 工具呼叫。ARM64 已確認基礎環境啟動與套件可取得，完整驗收仍需在另一台平台重跑。 [平台紀錄](logs/hw4/)

## 啟動自然語言 Agent

預設模型為 [Qwen2.5-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct)，採 Apache 2.0 授權。Ollama 標籤為 `qwen2.5:1.5b`，Q4_K_M 模型下載約 1 GB。相依意圖明確時，模型依 JSON Schema 回傳可核對的工具參數。事件、通勤和死線的計算以工具結果為準。

### 使用已安裝的 Ollama

先執行 `ollama pull qwen2.5:1.5b`，並啟動 Ollama 應用程式或 `ollama serve`。在作業系統可從 shell 執行 `ollama list` 確認模型已下載。複製 `.env.example` 到 `.env`（PowerShell 可用 `Copy-Item .env.example .env`）。預設以 `http://host.containers.internal:11434` 連線。

```bash
podman run --rm --env-file .env schedule-agent:hw4 python -m evaluation.live_smoke
podman run --rm -it --env-file .env -v schedule-agent-state:/app/storage schedule-agent:hw4
```

Linux 上如果 Ollama 只監聽同一台 Linux 主機的 `127.0.0.1`，將容器指令中的 `--env-file .env` 換成 `--network=host -e OLLAMA_URL=http://127.0.0.1:11434`。使用 Podman Machine 的電腦可以改採下節的共用容器網路。

### 使用獨立 Podman 網路

```bash
podman network create schedule-hw4
podman run -d --name schedule-ollama --network schedule-hw4 -v schedule-models:/root/.ollama docker.io/ollama/ollama:0.5.13
podman exec schedule-ollama ollama pull qwen2.5:1.5b
podman run --rm --network schedule-hw4 -e OLLAMA_URL=http://schedule-ollama:11434 schedule-agent:hw4 python -m evaluation.live_smoke
podman run --rm -it --network schedule-hw4 -e OLLAMA_URL=http://schedule-ollama:11434 -v schedule-agent-state:/app/storage schedule-agent:hw4
```

共用網路中兩個容器以名稱解析，無須把模型服務的 port 公開。Ollama 容器第一次啟動可能需要等待模型服務就緒。可用 `podman logs schedule-ollama` 查看啟動狀態。

### 操作範例與預期結果

| 操作 | 輸入或指令 | 預期觀察 |
|---|---|---|
| 任務延誤分析 | 請分析 DEV 延後 60 分鐘，使用相依版本 dag_v1，哪些任務會錯過期限？ | Agent 呼叫相依工具，列出 QA、REPORT 的裕量、路徑與資料版本 |
| 檢視週五行程 | 請查詢 2026-11-20 的行事曆 | 查詢工具回傳該日範例事件與行事曆版本 |
| 模擬寫入 | 以一般 CLI 提出新增事件，指定日期、起訖、地點，再檢查畫面的待審提案 | 核准前暫停。輸入 `n` 拒絕，或在確認欄位後輸入 `y`。可先重查日期，確認核准事件是否已保存 |
| 機器驗收 | `python -m evaluation.live_smoke` | 實際模型路徑的驗收 JSON 顯示 `passed: true` 或逐欄說明失敗檢核 |

可以在容器命令後加上 `python -m src.cli --prompt "你的問題"` 直接執行。用相同的 `schedule-agent-state` 具名卷保存核准事件和執行狀態。內建示範資料位於映像的 `/app/data`，資料日期是固定的測試日期。

## 設定與除錯

| 設定 | 預設與用途 |
|---|---|
| `OLLAMA_URL` | 模型伺服器根網址，示例檔為 `http://host.containers.internal:11434` |
| `LLM_BACKEND` | 預設 `ollama`，直接使用 Ollama 原生對話端點。相容端點用 `openai` |
| `LLM_MODEL` | 預設 `qwen2.5:1.5b`，應與已下載模型一致 |
| `LLM_TIMEOUT_SECONDS` | 預設 90 秒，可設 1–300 秒 |
| `LLM_BASE_URL` | OpenAI 相容模式的完整基底網址，例如 `http://127.0.0.1:11434/v1` |
| `LLM_API_KEY` | 相容模式使用的金鑰。連接 Ollama 時可使用占位值 `ollama` |
| `SERVER_USER_ID` | 部署者提供的資料身分，內建示範使用 `u_411385045` |

| 問題 | 檢查方式 |
|---|---|
| 找不到映像或套件 | 確認能連線至映像倉庫與 PyPI。查看 `podman build` 的第一個失敗步驟。架構可用 `podman info` 查詢。 |
| Agent 連不到模型 | 查 `ollama list`、容器網路名稱與 `OLLAMA_URL`。先以確定性 `impact` 命令確認程式與示範資料，再獨立驗證模型。 |
| 自然語言沒有選到正確工具 | 補上任務 ID、延後量及版本。精確驗收用 `impact`，模型驗收用 `evaluation.live_smoke`。 |
| 看不到之前的核准事件 | 啟動不同的容器時，請掛載同一個 `schedule-agent-state` 具名卷。查詢事件日期與其來源版本。 |
| 測試報告出現差異 | 查看 `results.jsonl` 的逐案預期值、實際值與差異。搭配資料版本和 `results.csv` 定位案例。 |

本機開發可用 Python 3.11 建立虛擬環境，執行 `python -m pip install -r requirements.lock.txt`，再執行 `python -m pytest -q`。不透過容器執行時，請提供本機可達的 Ollama 網址，例如 `http://127.0.0.1:11434`。

## 評分證據與版本

| 項目 | 對應資料 |
|---|---|
| 專案規劃文件 | [正式規劃](documents/HW4_Project_Planning.pdf)，含需求、架構、技術選擇與驗收計畫 |
| 技術文件 | [技術報告](documents/HW4_Technical_Report.pdf)，含工作流、工具、記憶、部署、失敗與效能 |
| 可執行 Agent | [Containerfile](Containerfile)、[程式碼](src/)、本頁建置與操作步驟 |
| 測試與評估 | [驗收案例與評估程式](evaluation/)、[20 案結果與 Podman 證據](logs/hw4/)、[自我評估](documents/HW4_Self_Evaluation.pdf) |

作業三的 12 案對照報告與紀錄保留在 [hw3 分支](https://github.com/MRsiasia/ai-agent-schedule/tree/hw3)。期末的決定性 20 案與真實模型驗收分別計分。期末資料與測量環境詳見技術報告。
