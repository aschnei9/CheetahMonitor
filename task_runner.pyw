"""Entry point for the Scheduled Task.

A .pyw run under pythonw.exe produces no console window. It also makes the
task independent of its working directory, which matters because schtasks
has no way to set one.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

from cheetahmon.cli import main

sys.exit(main(["once"]))
