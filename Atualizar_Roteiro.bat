@echo off
chcp 65001 >nul
cd /d "%~dp0"

:: Executa pipeline ETL
:: As etapas aparecem nesta janela e ficam gravadas em pipeline.log
python scripts\pipeline.py
if %ERRORLEVEL% NEQ 0 (
    msg * "ERRO na atualizacao do Roteiro. Veja o motivo no final do arquivo ETL\pipeline.log (planilha aberta, vazia ou com coluna faltando)."
    exit /b 1
)

:: Gera roteiro.html standalone (sem servidor, sem Python)
python scripts\gerar_index.py

:: Atualiza tambem os paineis Levitare e Moto (ICE BOYS).
:: Erro neles nao interrompe o Roteiro: so avisa e segue.
echo.
echo  Atualizando painel Levitare...
python scripts\gerar_levitare.py
if %ERRORLEVEL% NEQ 0 msg * "AVISO: o painel Levitare nao foi atualizado (planilha aberta ou rede indisponivel). O Roteiro foi atualizado normalmente."
echo.
echo  Atualizando painel Moto (ICE BOYS)...
python scripts\gerar_moto.py
if %ERRORLEVEL% NEQ 0 msg * "AVISO: o painel Moto nao foi atualizado (planilha aberta?). O Roteiro foi atualizado normalmente."

:: Mata servidor antigo, inicia novo oculto, abre o Roteiro e check_metas via HTTP
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8080 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }; Start-Process python -ArgumentList '-m','http.server','8080' -WindowStyle Hidden; Start-Sleep 2; Start-Process 'http://localhost:8080/roteiro.html'; Start-Sleep 1; Start-Process 'http://localhost:8080/check_metas.html'"

:: Envia dados atualizados para o GitHub (em segundo plano, nao bloqueia)
set MSG=Dados atualizados: %DATE% %TIME:~0,8%
powershell -NoProfile -WindowStyle Hidden -Command "cd '%~dp0'; git add -u; git commit -m '%MSG%'; git push origin main"
