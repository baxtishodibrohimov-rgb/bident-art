@echo off
rem Bident davomat agentini o'chirish (fayllar C:\BidentDavomat da qoladi). Administrator sifatida ishga tushiring.
schtasks /End /TN "Bident davomat" >nul 2>&1
taskkill /IM BidentDavomat.exe /F >nul 2>&1
schtasks /Delete /TN "Bident davomat" /F
echo Agent o'chirildi. Papkani C:\BidentDavomat qo'lda o'chirishingiz mumkin.
pause
