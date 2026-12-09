# UDP Arena

Windows desktop multiplayer arena game built with Python + Pygame and UDP networking. Default server port: UDP 5000.

## Release assets

Each published GitHub Release builds these Windows downloads:

- `UDP-Arena-Setup-vX.Y.Z.exe`: Client launcher installer. Players install this on their gaming PC.
- `UDP-Arena-Server-vX.Y.Z.exe`: Standalone server executable. The host installs/runs this on the PC that hosts the match. Python and Pygame are not required on the host PC.
- `ArenaClient-vX.Y.Z.zip`: Client payload downloaded automatically by the Launcher.
- `manifest.json`: Version, package URL and SHA-256 for client updates.
- `UDP-Arena-Server-Setup-Guide.txt`: Server startup and network setup notes.

## How to host a game

1. Download the `UDP-Arena-Server-vX.Y.Z.exe` asset on the host PC.
2. Run it and keep the server console window open. It listens on UDP 5000 on all interfaces by default.
3. Allow inbound UDP port 5000 in Windows Firewall.
4. For internet play, reserve a fixed LAN IPv4 for the host PC and forward UDP port 5000 on the router to that PC.
5. Client players install `UDP-Arena-Setup-vX.Y.Z.exe` and connect to the server address:
   - Same PC as server: `127.0.0.1`
   - Same LAN: host PC's private LAN IPv4
   - Outside the LAN: router's public IPv4 address or domain

If the router's WAN IPv4 differs from the public IPv4, or the WAN IPv4 is in a CGNAT range, inbound port forwarding may not work. Ask the ISP for a public IPv4 or host the server on a public VPS.

## Client automatic updates

The Launcher checks the latest public, non-prerelease GitHub Release each time it starts. It downloads the Client ZIP, validates SHA-256, installs the version under the current Windows user's LocalAppData folder, and launches the client.

The server executable is currently distributed as a separately versioned Release asset. Update the server when publishing a compatible server/client release, especially when the UDP packet protocol changes.

## Build and release

1. Keep `UDP_Arena_GitHub_Starter.zip` in the repository root. It contains the game source and assets used by the workflow.
2. Commit changes to the `.github/workflows/release.yml` workflow on `main`.
3. Create and publish a new GitHub Release from the latest `main` commit with a new tag such as `v1.0.1`.
4. GitHub Actions builds the Client, Launcher, Windows installer and standalone Server EXE, then attaches the release assets.
5. Verify the workflow succeeds and test the server/client connection before distributing widely.

## Notes

- Repository visibility is Public; repository source files and public Release assets can be downloaded by anyone.
- SHA-256 confirms that the downloaded Client payload matches the published manifest; it is not a substitute for code signing.
- The server executable runs as a console program. Closing its window or pressing Ctrl+C stops the server.
