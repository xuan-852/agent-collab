@echo off
cd /d "%~dp0"
echo Starting Gemini Web Bridge on http://127.0.0.1:17890 ...
node bridge-server.mjs
