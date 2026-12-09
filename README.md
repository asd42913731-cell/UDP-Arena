# UDP Arena

Windows 桌面版多人競技遊戲，使用 Python + Pygame，透過 UDP 連線，預設伺服器連接埠為 5000。

## 發佈目標

- 玩家第一次下載 Windows 安裝程式，安裝後從桌面或開始選單啟動。
- Launcher 每次啟動會查詢本 Repository 的最新正式 GitHub Release。
- 發現新版 Client 時自動下載、驗證 SHA-256、安裝並啟動。
- 玩家第一次開啟時輸入伺服器 IP／網域；設定會儲存在本機。
- 目前自動更新範圍是 Client；遊戲伺服器仍由管理者自行啟動與更新。

## 首次設定

1. 下載本專案提供的 `UDP_Arena_GitHub_Starter.zip`，並在 GitHub Repository 根目錄使用 **Add file → Upload files** 上傳它。
2. 確認 Repository 根目錄有這個 ZIP，並且 `.github/workflows/release.yml` 已存在。
3. 在 GitHub 點選 **Releases → Draft a new release**，建立標籤 `v1.0.0` 並發布。
4. GitHub Actions 會在 Windows runner 上建置 Client、Launcher 和安裝程式。
5. 工作流程成功後，Release 應包含：
   - `UDP-Arena-Setup-v1.0.0.exe`：玩家第一次安裝用。
   - `ArenaClient-v1.0.0.zip`：Launcher 自動更新用。
   - `manifest.json`：版本、下載網址和 SHA-256。
6. 先在 Windows 10/11 實機測試安裝、輸入伺服器 IP、連線遊玩及自動更新，不要未經測試就廣泛散佈。

## 後續更新 Client

更新步驟會以新的遊戲來源 ZIP 替換 Repository 根目錄的 `UDP_Arena_GitHub_Starter.zip`，再建立新的版本標籤，例如 `v1.0.1`。玩家下次啟動 Launcher 就會檢查並更新到最新正式版本。

## 注意

- Repository 是 Public，任何人都可以查看其中的原始碼和下載公開 Release。
- SHA-256 用於確認下載檔與發布時的檔案一致；正式公開發佈前仍建議加入程式碼簽章。
- 如果 Client 的網路封包格式有變動，Server 也必須同步更新，否則新舊版本可能無法互通。
