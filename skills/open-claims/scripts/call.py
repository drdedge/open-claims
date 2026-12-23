#!/usr/bin/env python3
"""Call one tool of the open-claims MCP server from Python. Needs the `mcp` package (version 2 or later).
  call.py                                  list the tools
  call.py <tool> ['{"arg": value}']        call it and print the answer as JSON
  call.py <tool> @args.json                arguments from a file
OPENCLAIMS_URL and OPENCLAIMS_TOKEN say which server. OPENCLAIMS_HOME is the repository, if not three levels up."""
import asyncio, json, os, pathlib, sys
from mcp import Client, StdioServerParameters

HOME = pathlib.Path(os.environ.get('OPENCLAIMS_HOME') or pathlib.Path(__file__).resolve().parents[3])

async def main(argv):
    env = {k: v for k, v in os.environ.items() if k.startswith('OPENCLAIMS_') or k in ('PATH', 'HOME', 'ID_TOKEN', 'SYSTEMROOT')}
    server = StdioServerParameters(command=sys.executable, args=[str(HOME / 'mcp_server' / 'server.py')], env=env)
    async with Client(server) as client:
        if not argv:
            for t in (await client.list_tools()).tools: print(f'{t.name}: {t.description}')
            return 0
        raw = argv[1] if len(argv) > 1 else '{}'
        if raw.startswith('@'): raw = pathlib.Path(raw[1:]).read_text(encoding='utf-8')
        r = await client.call_tool(argv[0], json.loads(raw))
        if r.structured_content is not None:
            out = r.structured_content
            out = out['result'] if set(out) == {'result'} else out
            if isinstance(out, dict) and out.get('page'):          # a whole paper: too long to print
                f = pathlib.Path(f'job-{out["job"]}.md'); f.write_text(out['page'], encoding='utf-8'); out['page'] = str(f.resolve())
            print(json.dumps(out, indent=1))
        else: print('\n'.join(c.text for c in r.content if c.type == 'text'))
        return 1 if r.is_error else 0

if __name__ == '__main__': sys.exit(asyncio.run(main(sys.argv[1:])))
