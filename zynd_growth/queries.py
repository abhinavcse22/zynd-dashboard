"""Extends existing topic/README searches with dated, partitionable families."""
from datetime import datetime, timezone, timedelta

SEED_TARGET_REPOS = [
    # Partner / Voice AI
    'n8n-io/n8n',
    'livekit/agents',
    'pipecat-ai/pipecat',
    'elevenlabs/elevenlabs-python',
    'vapi-ai/mcp-server',
    # GTM / Browser / Web Agents
    'browser-use/browser-use',
    'firecrawl/firecrawl',
    'composiohq/composio',
    'CopilotKit/CopilotKit',
    # Top Agent Frameworks
    'openclaw/openclaw',
    'langgenius/dify',
    'langflow-ai/langflow',
    'langchain-ai/langgraph',
    'crewAIInc/crewAI',
    'agno-agi/agno',
    'pydantic/pydantic-ai',
    'mem0ai/mem0',
    'NousResearch/hermes-agent',
    'FlowiseAI/Flowise',
    'infiniflow/ragflow',
    # MCP & CLI Agents
    'modelcontextprotocol/servers',
    'punkpeye/awesome-mcp-servers',
    'google-gemini/gemini-cli',
]

USER_SEARCH_QUERIES = [
    'location:Delhi repos:>3 followers:>1',
    'location:"New Delhi" repos:>3',
    'location:Noida repos:>3',
    'location:Gurugram repos:>3',
    'location:Gurgaon repos:>3',
    'location:Ghaziabad repos:>2',
    'location:Faridabad repos:>2',
    'location:India language:Python repos:>5',
    'location:India language:TypeScript repos:>5',
    'location:Bengaluru repos:>5 followers:>2',
    'location:Bangalore repos:>5 followers:>2',
    'location:Mumbai repos:>5 followers:>2',
    'location:Hyderabad repos:>5 followers:>2',
    'location:Pune repos:>5 followers:>2',
    'location:Chennai repos:>5 followers:>2',
    'location:Jaipur repos:>3',
    'location:Chandigarh repos:>3',
    'location:Delhi "AI" OR "agent" OR "LLM"',
    '"IIT Delhi" OR "DTU" OR "NSUT" OR "IIIT Delhi" repos:>2',
]

RECENT_HACKATHON_REPO_TEMPLATES = [
    '("hackathon" OR "devpost" OR "devfolio" OR "unstop" OR "dorahacks") ("ai agent" OR "llm" OR "mcp" OR "voice agent" OR "n8n" OR "rag") created:>={recent_90d}',
    'topic:hackathon ("agent" OR "ai" OR "automation" OR "voice") created:>={recent_90d}',
    '("smart india hackathon" OR "sih 2026" OR "ethindia" OR "hackcbs" OR "hackdtu" OR "hacknsut" OR "delhi hackathon" OR "india hackathon") created:>={recent_90d}',
    '("elevenlabs" OR "n8n" OR "langgraph" OR "crewai" OR "livekit" OR "browser-use") ("hackathon" OR "submission" OR "demo") created:>={recent_90d}',
    '("devfolio.co" OR "devpost.com" OR "dorahacks.io") ("agent" OR "ai" OR "automation") created:>={recent_90d}',
]


def recent_hackathon_repos(days=180):
    today = datetime.now(timezone.utc).date()
    recent_90d = (today-timedelta(days=min(days, 90))).isoformat()
    return [template.format(recent_90d=recent_90d) for template in RECENT_HACKATHON_REPO_TEMPLATES]


def seed_repo_queries(repos=None):
    return [
        {
            'kind': 'repository',
            'repo_full_name': full_name,
            'category': 'agents',
            'root': f'seed:{full_name.lower()}',
            'query': f'seed:{full_name.lower()}',
        }
        for full_name in (SEED_TARGET_REPOS if repos is None else repos)
    ]


FAMILIES = {
    # OR alternatives use separate roots so date/archive/fork bounds apply to each.
    'hackathon': ['hackathon AI', 'devfolio', 'devpost', '"MLH" hackathon', 'hackathon agent'],
    'recent_hackathons': list(RECENT_HACKATHON_REPO_TEMPLATES),
    'agents': ['topic:ai-agent', 'langgraph in:readme', 'crewai in:readme',
               '"openai-agents" in:readme', '"multi-agent" in:readme',
               'langchain in:readme', 'autogen in:readme',
               '"google adk" in:readme', '"google-adk" in:readme',
               '"semantic-kernel" in:readme', '"pydantic-ai" in:readme',
               'llamaindex in:readme', 'agno in:readme',
               '"mcp server" in:readme', '"model context protocol" in:readme',
               'dify in:readme', 'flowise in:readme', 'langflow in:readme'],
    'gtm': ['"sales automation" in:readme', '"marketing automation" in:readme',
            '"lead generation" in:readme', '"CRM" "agent" in:readme',
            '"sales intelligence" in:readme',
            '"business process automation" in:readme', '"workflow automation" in:readme'],
    'ecosystem': ['n8n AI in:readme', 'elevenlabs in:readme', '"vercel ai" in:readme',
                  'livekit in:readme', '"voice agent" in:readme', '"voice ai" in:readme',
                  '"rag" "agent" in:readme', '"vector database" "agent" in:readme'],
    'students': ['hackathon college AI', 'hackathon India AI', 'hackathon student agent',
                 'hackathon Delhi', 'hackathon Noida', 'hackathon Gurugram',
                 'hackathon Bengaluru', 'hackathon IIT', 'hackathon IIIT',
                 'hackathon DTU', 'hackathon NSUT', 'hackathon unstop', 'hackathon devfolio'],
    'delhi_india_users': list(USER_SEARCH_QUERIES),
}


def build_queries(categories=None, days=180, technologies=None, prioritize_india=None, include_seed_repos=False):
    today = datetime.now(timezone.utc).date()
    cutoff = (today-timedelta(days=days)).isoformat()
    recent_90d = (today-timedelta(days=min(days, 90))).isoformat()
    result = []
    if include_seed_repos:
        result.extend(seed_repo_queries())
    if categories is None:
        selected = list(FAMILIES) if prioritize_india is not False else [c for c in FAMILIES if c != 'delhi_india_users']
    else:
        selected = list(categories)
        if prioritize_india is True and 'delhi_india_users' not in selected:
            selected.append('delhi_india_users')
    # Interleave categories so an early cap does not consume only one audience.
    for i in range(max(map(len, FAMILIES.values()))):
        for category in selected:
            for term in FAMILIES[category][i:i+1]:
                if category == 'delhi_india_users':
                    result.append({'kind': 'user_search',
                                   'category': category,
                                   'query': term,
                                   'sort': 'repositories',
                                   'order': 'desc'})
                    continue
                if category == 'recent_hackathons':
                    formatted = term.format(recent_90d=recent_90d)
                    result.append({'category': 'hackathon',
                                   'query': f'{formatted} archived:false fork:false',
                                   'start': recent_90d,
                                   'end': today.isoformat()})
                    continue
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
