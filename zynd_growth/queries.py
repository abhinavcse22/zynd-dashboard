"""Extends existing topic/README searches with dated, partitionable families."""
from datetime import datetime, timezone, timedelta

SEED_TARGET_REPOS = [
    # Partners / Voice AI / Indic AI
    'n8n-io/n8n',
    'elevenlabs/elevenlabs-python',
    'elevenlabs/elevenlabs-js',
    'livekit/agents',
    'pipecat-ai/pipecat',
    'vapi-ai/mcp-server',
    'bolna-ai/bolna',
    'AI4Bharat/IndicTrans2',
    'AI4Bharat/Airavata',
    'vocode/vocode-core',
    'activepieces/activepieces',
    'windmill-labs/windmill',
    'triggerdotdev/trigger.dev',
    'inngest/inngest',
    'kestra-io/kestra',
    # GTM / CRM / Sales / Outreach / Growth Analytics
    'twentyhq/twenty',
    'frappe/crm',
    'chatwoot/chatwoot',
    'posthog/posthog',
    'calcom/cal.com',
    'novuhq/novu',
    'resend/react-email',
    'resend/resend-node',
    'knadh/listmonk',
    'mautic/mautic',
    'umami-software/umami',
    'plausible/analytics',
    'browser-use/browser-use',
    'firecrawl/firecrawl',
    'unclecode/crawl4ai',
    'apify/crawlee',
    'composiohq/composio',
    'CopilotKit/CopilotKit',
    'browserbase/stagehand',
    'skyvern-ai/skyvern',
    'e2b-dev/e2b',
    # Multi-Agent / A2A / MCP / Frameworks (Zynd Protocol Fit)
    'a2aproject/A2A',
    'modelcontextprotocol/servers',
    'punkpeye/awesome-mcp-servers',
    'modelcontextprotocol/python-sdk',
    'modelcontextprotocol/typescript-sdk',
    'openclaw/openclaw',
    'langgenius/dify',
    'langflow-ai/langflow',
    'langchain-ai/langgraph',
    'crewAIInc/crewAI',
    'microsoft/autogen',
    'agno-agi/agno',
    'pydantic/pydantic-ai',
    'openai/openai-agents-python',
    'huggingface/smolagents',
    'mastra-ai/mastra',
    'letta-ai/letta',
    'mem0ai/mem0',
    'getzep/graphiti',
    'NousResearch/hermes-agent',
    'FlowiseAI/Flowise',
    'infiniflow/ragflow',
    'run-llama/llama_index',
    'vercel/ai',
    'google/adk-python',
    'camel-ai/camel',
    'FoundationAgents/MetaGPT',
    # Coding Agents / AI Product Builders
    'google-gemini/gemini-cli',
    'All-Hands-AI/OpenHands',
    'cline/cline',
    'Aider-AI/aider',
    'RooCodeInc/Roo-Code',
    'langfuse/langfuse',
    'Arize-ai/phoenix',
    'lobehub/lobe-chat',
    'open-webui/open-webui',
    'Mintplex-Labs/anything-llm',
]

USER_SEARCH_QUERIES = [
    # Offline hubs: Delhi NCR & Pune kept broad for high recall
    'location:Delhi repos:>3 followers:>1',
    'location:"New Delhi" repos:>3',
    'location:Noida repos:>3',
    'location:Gurugram repos:>3',
    'location:Gurgaon repos:>3',
    'location:Ghaziabad repos:>2',
    'location:Faridabad repos:>2',
    'location:Pune repos:>3',
    'location:Delhi "AI" OR "agent" OR "LLM"',
    '"IIT Delhi" OR "DTU" OR "NSUT" OR "IIIT Delhi" repos:>2',
    # High-intent India & global tech hubs (AI/agent/LLM/automation/growth qualified)
    'location:India language:Python "AI" OR "agent" OR "LLM" repos:>5',
    'location:India language:TypeScript "AI" OR "agent" OR "automation" repos:>5',
    'location:Bengaluru "AI" OR "agent" OR "LLM" OR "automation" repos:>3',
    'location:Bangalore "AI" OR "agent" OR "LLM" OR "growth" repos:>3',
    'location:Mumbai "AI" OR "agent" OR "LLM" OR "automation" repos:>3',
    'location:Hyderabad "AI" OR "agent" OR "LLM" OR "automation" repos:>3',
    'location:Chennai "AI" OR "agent" OR "LLM" OR "automation" repos:>3',
    'location:Jaipur "AI" OR "agent" OR "LLM" repos:>2',
    'location:Chandigarh "AI" OR "agent" OR "LLM" repos:>2',
    'location:"San Francisco" "AI agent" OR "LLM" OR "GTM" repos:>5',
    'location:"New York" "AI agent" OR "LLM" OR "growth" repos:>5',
    'location:London "AI agent" OR "LLM" OR "automation" repos:>5',
    'location:Singapore "AI agent" OR "LLM" OR "automation" repos:>4',
    'location:Berlin "AI agent" OR "LLM" OR "automation" repos:>4',
]

RECENT_HACKATHON_REPO_TEMPLATES = [
    '("hackathon" OR "devpost" OR "devfolio" OR "unstop" OR "dorahacks") ("ai agent" OR "llm" OR "mcp" OR "voice agent" OR "n8n" OR "rag") created:>={recent_90d}',
    'topic:hackathon ("agent" OR "ai" OR "automation" OR "voice") created:>={recent_90d}',
    '("smart india hackathon" OR "sih 2026" OR "ethindia" OR "hackcbs" OR "hackdtu" OR "hacknsut" OR "delhi hackathon" OR "india hackathon" OR "pune hackathon") created:>={recent_90d}',
    '("elevenlabs" OR "n8n" OR "sarvam" OR "bolna" OR "langgraph" OR "crewai" OR "livekit" OR "browser-use") ("hackathon" OR "submission" OR "demo") created:>={recent_90d}',
    '("devfolio.co" OR "devpost.com" OR "dorahacks.io" OR "lablab.ai") ("agent" OR "ai" OR "automation") created:>={recent_90d}',
    '("lablab.ai" OR "ethglobal" OR "hackmit" OR "treehacks") ("ai" OR "agent" OR "voice" OR "llm") created:>={recent_90d}',
    '("ai hackathon" OR "agent hackathon" OR "voice hackathon" OR "gtm hackathon") created:>={recent_90d}',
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
               'dify in:readme', 'flowise in:readme', 'langflow in:readme',
               '"a2a" "agent" in:readme'],
    'gtm': ['"sales automation" in:readme', '"marketing automation" in:readme',
            '"lead generation" in:readme', '"CRM" "agent" in:readme',
            '"sales intelligence" in:readme',
            '"business process automation" in:readme', '"workflow automation" in:readme',
            '("lead generation" OR "sales agent" OR "cold outreach" OR "gtm agent" OR "lead enrichment" OR "sdr agent") ("ai" OR "llm" OR "agent")'],
    'ecosystem': ['n8n AI in:readme', 'elevenlabs in:readme', '"vercel ai" in:readme',
                  'livekit in:readme', '"voice agent" in:readme', '"voice ai" in:readme',
                  '"rag" "agent" in:readme', '"vector database" "agent" in:readme',
                  'sarvam in:readme', 'bolna in:readme', 'ai4bharat in:readme',
                  'pipecat in:readme'],
    'students': ['hackathon college AI', 'hackathon India AI', 'hackathon student agent',
                 'hackathon Delhi', 'hackathon Noida', 'hackathon Gurugram',
                 'hackathon Pune', 'hackathon Bengaluru', 'hackathon IIT', 'hackathon IIIT',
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
