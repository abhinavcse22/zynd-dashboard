"""Extends existing topic/README searches with dated, partitionable families."""
from datetime import datetime, timezone, timedelta

FAMILIES = {
    'hackathon': ['hackathon AI', 'devfolio', 'devpost', '"MLH" hackathon', 'hackathon agent'],
    'agents': ['topic:ai-agent', 'langgraph in:readme', 'crewai in:readme',
               '"openai-agents" in:readme', '"multi-agent" in:readme'],
    'gtm': ['"sales automation" in:readme', '"marketing automation" in:readme',
            '"lead generation" in:readme', '"CRM" "agent" in:readme'],
    'ecosystem': ['n8n AI in:readme', 'elevenlabs in:readme', '"vercel ai" in:readme'],
    'students': ['hackathon college AI', 'hackathon India AI', 'hackathon student agent'],
}


def build_queries(categories=None, days=180, technologies=None):
    today = datetime.now(timezone.utc).date()
    cutoff = (today-timedelta(days=days)).isoformat()
    result = []
    selected = categories if categories is not None else list(FAMILIES)
    # Interleave categories so an early cap does not consume only one audience.
    for i in range(max(map(len, FAMILIES.values()))):
        for category in selected:
            for term in FAMILIES[category][i:i+1]:
                if not any(x in term for x in ('in:', 'topic:')):
                    term += ' in:name,description,readme'
                if category == 'students' or category == 'hackathon' and term.startswith('hackathon'):
                    term += ' topic:hackathon'
                result.append({'category': category,
                               'query': f'{term} pushed:>={cutoff} archived:false fork:false',
                               'start': cutoff if category in ('hackathon', 'students') else '2020-01-01',
                               'end': today.isoformat()})
    for tech in technologies or []:
        tech = tech.strip().replace('"', '')
        if tech:
            result.append({'category': 'ecosystem',
                           'query': f'"{tech}" in:readme pushed:>={cutoff} archived:false fork:false',
                           'start': '2020-01-01', 'end': today.isoformat()})
    return result


def split_window(payload):
    from datetime import date
    start, end = date.fromisoformat(payload['start']), date.fromisoformat(payload['end'])
    if start >= end:
        if not payload.get('language_partition'):
            languages = ['Python', 'JavaScript', 'TypeScript', 'Jupyter Notebook']
            variants = [f'language:"{language}"' for language in languages]
            variants.append(' '.join(f'-language:"{language}"' for language in languages))
            return [{**payload, 'query': payload['query']+' '+variant,
                     'language_partition': True, 'page': 1} for variant in variants]
        if not payload.get('star_partition'):
            return [{**payload, 'query': payload['query']+' '+variant,
                     'star_partition': True, 'page': 1} for variant in ['stars:0', 'stars:>=1']]
        return []
    mid = start + (end-start)//2
    return [{**payload, 'end': mid.isoformat(), 'page': 1},
            {**payload, 'start': (mid+timedelta(days=1)).isoformat(), 'page': 1}]
