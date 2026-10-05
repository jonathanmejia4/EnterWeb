# Make web-agent/ importable (anti_detection, applicator, mcp_server) for the pytest suites.
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
