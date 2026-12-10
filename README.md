# UDP Arena

UDP 多人競技遊戲，Windows 桌面版。使用 Python + Pygame 作為遊戲客戶端，Client 與 Server 透過 IPv4 UDP 傳輸遊戲資料，預設連接埠為 UDP 5000。

## 玩家安裝方式

玩家只需要下載並安裝 GitHub Release 裡的 `UDP-Arena-Setup-vX.Y.Z.exe`。不需要另外安裝 Python 或 Pygame。

Launcher 每次啟動會檢查最新正式 GitHub Release；有新版 Client 時會下載 Client ZIP、驗證 SHA-256、安裝並啟動。

## 多伺服器功能（新版）

Launcher 提供兩個主要入口：

- **加入伺服器**：輸入朋友提供的 IP／網域與連接埠（預設 5000），查詢伺服器名稱、人數、上限及密碼需求。成功加入後才會保存到本機清單。
- **建立伺服器**：設定伺服器名稱、可選加入密碼、最大玩家數（2～4）。Launcher 會從同一個 GitHub Release 自動下載 Server EXE，並使用 Release SHA-256 驗證；下載一次後會快取在本機，下次建立不必重複下載。

已保存的伺服器可以直接「加入」或「刪除」。刪除只會移除本機清單紀錄，不會關閉遠端伺服器。無法探測到的伺服器會顯示離線並保留，避免短暫斷線造成紀錄遺失。

可選擇在本機記住伺服器密碼。Windows 使用 DPAPI 加密，綁定目前 Windows 帳戶；不會以明文寫入伺服器清單。密碼驗證使用 PBKDF2-HMAC-SHA256 衍生金鑰和一次性 HMAC challenge-response；密碼不會直接出現在 UDP 封包中。遊戲資料本身仍是 UDP JSON，並非加密通道。

## Server 運作方式

玩家電腦只要安裝 Client。第一次按「建立伺服器」時，Launcher 會自動下載同版本的 `UDP-Arena-Server-vX.Y.Z.exe`，驗證後保存並啟動。Server 會開啟獨立控制台，主機需要保持該視窗運作。伺服器電腦不需要安裝 Python 或 Pygame。

## 網路設定

- Server 預設監聽 `0.0.0.0:5000/UDP`。
- 同一台電腦的 Client 使用 `127.0.0.1`。
- 同一區域網路的玩家使用主機的私人 LAN IPv4。
- 不同網路的玩家使用主機網路的公開 IPv4 或網域。
- 外網連線需要允許 Windows 防火牆 UDP 5000，並將路由器 UDP 5000 轉發到主機固定的 LAN IPv4。
- 若路由器 WAN IPv4 與公開 IPv4 不同，或 WAN 位址在 CGNAT 範圍，傳統連接埠轉發可能不可行；可向 ISP 申請公開 IPv4，或改用公開 VPS。
- 目前不提供中央伺服器目錄；玩家需要從房主取得 IP／網域後手動加入。

## 本機資料位置

- 設定：`%LOCALAPPDATA%\UDP Arena\settings.json`
- 已保存伺服器：`%LOCALAPPDATA%\UDP Arena\servers.json`
- Client 版本：`%LOCALAPPDATA%\UDP Arena\versions\`
- Server 版本：`%LOCALAPPDATA%\UDP Arena\server_versions\`

## 原始碼與建置

Repository 根目錄只保留主要入口，建置素材集中在資料夾內：

- `src/client.py`：完整 Client 原始碼，已直接整合 v1.0.10／v1.0.11 的 HUD、FPS 與子彈顏色更新；Windows 建置直接複製此檔，不再連續套用 Client 補丁。
- `build/source/UDP-Arena-MultiServer-Source-v1.0.8.zip`：保留的 Server、Launcher 與測試基礎原始碼。
- `build/assets/UDP-Arena-Retained-Assets.zip`：保留的原始美術與安裝設定，提供未修改的 `ruins_background.png` 及 `installer.iss`。
- `src/assets/powerups/powerup_atlas.png`：透明背景的 3 欄 × 2 列道具圖集，包含六種道具造型。
- `build/patches/UDP-Arena-Powerups-Patch-v1.0.8.patch.gz`：Server 道具與 Buff 系統基礎修補。
- `build/patches/UDP-Arena-Client-Visual-HUD-v1.0.10.patch`、`UDP-Arena-Client-Options-v1.0.11.patch`：Client 歷史更新補丁留檔；目前正式建置不再逐一套用，避免補丁上下文不一致。

GitHub Actions 使用固定路徑，不從根目錄掃描帶有 `(1)`、`(2)` 等尾碼的重複 ZIP。v1.0.11 建置會檢查 FPS、Buff 圖示、子彈 owner 色彩，以及道具生成環距離是否正確；Client、Server、Launcher 會先通過 Python 語法檢查，再進行 Windows 打包。

發布新版本時，從最新 `main` 建立並發布新 tag（例如 `v1.0.2`）。GitHub Actions 成功後，Release 會包含：

- `UDP-Arena-Setup-vX.Y.Z.exe`：第一次安裝用。
- `UDP-Arena-Client-vX.Y.Z.zip`：Launcher 自動更新用。
- `manifest.json`：版本及 SHA-256。
- `UDP-Arena-Server-vX.Y.Z.exe`：建立伺服器時由 Launcher 自動下載。
- `UDP-Arena-Server-Setup-Guide-vX.Y.Z.txt`：伺服器網路設定說明。

## 測試狀態

目前多伺服器 Client/Server 程式已完成 Python 語法檢查，以及 UDP server query、密碼 challenge-response、正確／錯誤密碼和加入流程測試。尚未完成 Windows 桌面 Tkinter UI、DPAPI、PyInstaller 安裝程式、多人外網連線的端對端實機驗收。GitHub Actions 建置成功不等於已完成所有實機測試。


## Launcher 和本機伺服器清單補充

- 遊戲內按 ESC 開啟設定後，可以按「更改伺服器」返回 Launcher 的伺服器選擇頁；Client 會先送出離開封包，再重新開啟 Launcher。
- 名稱輸入畫面的設定選單也提供「更改伺服器」。
- 已保存清單不會保存 `127.0.0.1`、`localhost`、`::1` 等 loopback 位址，因為它們只指向目前這台電腦；Launcher 下次啟動會自動清理既有的 loopback 記錄。
- 本機建立 Server 時，Client 仍可用 `127.0.0.1:5000` 連線，但不會把這個本機位址加入可分享的伺服器清單。
