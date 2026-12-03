"""用 MCP SDK 调用已审核的本地 stdio Server。"""

import asyncio
import json
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    plan = json.loads(Path('/work/.aiws-mcp-plan.json').read_text())
    server = StdioServerParameters(command=sys.executable, args=['-B', '/work/skill/' + plan['server']],
        cwd='/work/workspace', env={'PYTHONDONTWRITEBYTECODE': '1'})
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        result = await session.call_tool(plan['tool'], arguments=plan['arguments'])
        print(result.model_dump_json(exclude_none=True))
        if result.isError:
            raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
