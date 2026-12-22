"""Save the dashboard with its data inside, as one file that opens without a server.
usage: snapshot.py out.html   (OPENCLAIMS_URL and OPENCLAIMS_TOKEN as for openclaims.py)"""
import datetime, json, pathlib, sys
import openclaims

def build(api=openclaims.api):
    data = {'taken': datetime.datetime.now(datetime.timezone.utc).strftime('%d %b %Y %H:%M UTC'), 'stats': api('/stats'),
            'links': api('/links', status='all', limit=500), 'claims': api('/claims', limit=500),
            'papers': api('/papers', read='true', limit=500),
            'problems': api('/problems', linked='true', limit=200) + api('/problems', kind='paper', limit=200)}
    data['problems'] = list({p['id']: p for p in data['problems']}.values())
    page = (pathlib.Path(__file__).resolve().parent.parent / 'web' / 'index.html').read_text(encoding='utf-8')
    blob = json.dumps(data).replace('<', '\\u003c')       # nothing in the data can end the script element
    return page.replace('<script>', f'<script>window.SNAPSHOT={blob};</script>\n<script>', 1)

if __name__ == '__main__':
    pathlib.Path(sys.argv[1]).write_text(build(), encoding='utf-8')
