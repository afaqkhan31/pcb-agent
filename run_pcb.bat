@echo off
rem One command for the whole pipeline.
rem   run_pcb.bat dual_rail                 (an example from the examples folder, no Gemini key needed)
rem   run_pcb.bat "5V 1A supply from 12V DC, 5x5 cm"   (one plain-English line)
if "%~1"=="" (
  echo Usage: run_pcb.bat dual_rail   or   run_pcb.bat "your request in one line"
  exit /b 1
)
if exist "examples\%~1.json" (
  py -m pipeline --example "%~1" --all
) else (
  py -m pipeline --prompt "%~1" --all
)
exit /b %errorlevel%
