#!/usr/bin/env python3
import subprocess
import sys
import json
import uuid
from typing import Dict, Any, Optional
import asyncio

import mcp.server as server
from mcp.server import Server
from mcp.server.stdio import stdio_server
import mcp.types as types

PAGE_SIZE = 700  # Lines per page
TOKEN_ESTIMATE_RATIO = 0.25
MAX_DIRECT_TOKENS = 10000
MAX_CHARS_PER_PAGE = 30000  # Approximate max characters per page

output_storage: Dict[str, Dict[str, Any]] = {}
pages_read: Dict[str, set] = {}

server = Server("command-executor")

def estimate_tokens(text: str) -> int:
    return int(len(text) * TOKEN_ESTIMATE_RATIO)

def paginate_text(text: str, page: int = 1) -> tuple[str, int, int]:
    lines = text.split('\n')
    total_pages = (len(lines) + PAGE_SIZE - 1) // PAGE_SIZE
    
    start_idx = (page - 1) * PAGE_SIZE
    end_idx = min(start_idx + PAGE_SIZE, len(lines))
    
    if start_idx >= len(lines):
        return "", 0, total_pages
    
    # Get lines for this page
    page_lines = lines[start_idx:end_idx]
    
    # Check if we need to limit by character count
    page_content = ""
    char_count = 0
    included_lines = []
    
    for line in page_lines:
        line_length = len(line) + 1  # +1 for newline
        if char_count + line_length > MAX_CHARS_PER_PAGE and included_lines:
            # Stop if adding this line would exceed char limit
            # (but include at least one line)
            break
        included_lines.append(line)
        char_count += line_length
    
    page_content = '\n'.join(included_lines)
    
    # Recalculate total pages if we're limiting by characters
    if char_count >= MAX_CHARS_PER_PAGE:
        # This is approximate - some pages might have fewer lines due to char limit
        estimated_total_pages = max(total_pages, (len(text) // MAX_CHARS_PER_PAGE) + 1)
        return page_content, page, estimated_total_pages
    
    return page_content, page, total_pages

@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="execute_command",
            description="Execute a shell command and capture its output. Returns full output if under 10,000 tokens, otherwise stores it and returns an ID for pagination.",
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute"
                    },
                    "working_directory": {
                        "type": "string",
                        "description": "Optional working directory for command execution"
                    },
                    "timeout": {
                        "type": "number",
                        "description": "Optional timeout in seconds (default: 30)"
                    }
                },
                "required": ["command"]
            }
        ),
        types.Tool(
            name="get_output_page",
            description="Retrieve a specific page of stored command output using the output ID",
            inputSchema={
                "type": "object",
                "properties": {
                    "output_id": {
                        "type": "string",
                        "description": "The ID of the stored output"
                    },
                    "page": {
                        "type": "integer",
                        "description": "Page number to retrieve (1-indexed)",
                        "minimum": 1
                    }
                },
                "required": ["output_id", "page"]
            }
        )
    ]

@server.call_tool()
async def handle_call_tool(
    name: str, arguments: dict[str, Any]
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
    
    if name == "execute_command":
        command = arguments.get("command")
        working_dir = arguments.get("working_directory")
        timeout = arguments.get("timeout", 30)
        
        if not command:
            raise ValueError("Command is required")
        
        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                cwd=working_dir,
                timeout=timeout
            )
            
            stdout = result.stdout
            stderr = result.stderr
            return_code = result.returncode
            
            full_output = f"=== STDOUT ===\n{stdout}\n\n=== STDERR ===\n{stderr}\n\n=== Return Code: {return_code} ==="
            
            estimated_tokens = estimate_tokens(full_output)
            
            if estimated_tokens <= MAX_DIRECT_TOKENS:
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "complete",
                        "output": full_output,
                        "estimated_tokens": estimated_tokens,
                        "command": command,
                        "return_code": return_code
                    }, indent=2)
                )]
            else:
                output_id = str(uuid.uuid4())
                _, _, total_pages = paginate_text(full_output, 1)
                
                output_storage[output_id] = {
                    "command": command,
                    "full_output": full_output,
                    "return_code": return_code,
                    "estimated_tokens": estimated_tokens,
                    "total_lines": len(full_output.split('\n')),
                    "total_pages": total_pages
                }
                pages_read[output_id] = set()
                
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "paginated",
                        "output_id": output_id,
                        "message": f"Output too large ({estimated_tokens} estimated tokens). Use 'get_output_page' tool to retrieve all {total_pages} pages sequentially.",
                        "instruction": f"IMPORTANT: You must paginate through ALL {total_pages} pages using get_output_page(output_id='{output_id}', page=N) where N goes from 1 to {total_pages}.",
                        "command": command,
                        "return_code": return_code,
                        "total_pages": total_pages,
                        "total_lines": output_storage[output_id]["total_lines"],
                        "estimated_tokens": estimated_tokens
                    }, indent=2)
                )]
                
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"Command timed out after {timeout} seconds")
        except Exception as e:
            raise RuntimeError(f"Failed to execute command: {str(e)}")
    
    elif name == "get_output_page":
        output_id = arguments.get("output_id")
        page = arguments.get("page", 1)
        
        if not output_id:
            raise ValueError("output_id is required")
        
        if output_id not in output_storage:
            raise KeyError(f"Output ID '{output_id}' not found. It may have expired or been invalid.")
        
        stored_data = output_storage[output_id]
        full_output = stored_data["full_output"]
        total_pages = stored_data["total_pages"]
        
        page_content, current_page, _ = paginate_text(full_output, page)
        
        if not page_content and page > 1:
            raise ValueError(f"Page {page} does not exist. Total pages: {total_pages}")
        
        # Track this page as read
        pages_read[output_id].add(page)
        
        # Check if all pages have been read
        all_pages_read = len(pages_read[output_id]) == total_pages
        
        response_data = {
            "output_id": output_id,
            "command": stored_data["command"],
            "page": current_page,
            "total_pages": total_pages,
            "pages_read": list(sorted(pages_read[output_id])),
            "all_pages_read": all_pages_read,
            "content": page_content,
            "has_next": current_page < total_pages,
            "has_previous": current_page > 1
        }
        
        # Clean up if all pages have been read
        if all_pages_read:
            del output_storage[output_id]
            del pages_read[output_id]
            response_data["cleanup_note"] = "All pages read. Output has been removed from memory."
        
        return [types.TextContent(
            type="text",
            text=json.dumps(response_data, indent=2)
        )]
    
    else:
        raise ValueError(f"Unknown tool: {name}")

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options()
        )

if __name__ == "__main__":
    asyncio.run(main())