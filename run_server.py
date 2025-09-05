#!/usr/bin/env python3
import os
import sys

# Add the current directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Import and run the server
from command_executor_mcp import main
import asyncio

if __name__ == "__main__":
    asyncio.run(main())