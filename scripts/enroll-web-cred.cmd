@echo off
chcp 65001 >nul
echo === 罗孚外部网站登录凭证本地加密录入（Windows DPAPI）===
echo 提示：请在 AI 主机桌面（Session 1）本地运行，切勿经钉钉发送明文密码。
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\work\nuvo_agent\scripts\enroll-web-cred.ps1" %*
