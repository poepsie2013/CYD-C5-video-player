@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
start "" pythonw cyd_anim_maker.py
