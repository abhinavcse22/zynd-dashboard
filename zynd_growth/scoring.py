"""Explainable project evidence. Profile update/star dates are not coding activity."""
import re
import json
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone

VERSION = '1.3'
FRAMEWORKS = r'langgraph|langchain|crewai|autogen|google[- ]adk|semantic[- ]kernel|pydantic[- ]ai|llama[- ]?index|agno|dify|flowise|langflow|smolagents|mastra|letta|metagpt|graphiti'
AGENTS = r'\b(ai[- ]agents?|'+FRAMEWORKS+r'|multi[- ]agent|autonomous[- ]agent|openai[- /_]agents|agentic|model context protocol|mcp[- ]server|a2a|voice[- ]agents?)\b'
GTM = r'\b(sales|marketing|lead generation|lead enrichment|sdr|revops|outbound|cold email|crm|customer acquisition|market research|social media|content generation|growth hacking|growth|business intelligence|sales intelligence|business process automation|workflow automation)\b'
TECH = r'\b('+FRAMEWORKS+r'|n8n|elevenlabs|sarvam|bolna|ai4bharat|pipecat|a2a|openai|claude|gemini|replit|vercel(?: ai(?: sdk)?)?|hugging[- ]?face|groq|rag|voice[- ](?:ai|agents?)|playwright|mcp|livekit|fastapi|streamlit|supabase|ollama|vector[- ](?:db|database)|sales intelligence)\b'
HACK = r'\b(hackathon|devpost|devfolio|mlh|unstop|dorahacks|lablab\.ai|ethglobal|hackmit|treehacks)\b'
INDIA_CITIES = ('india', 'delhi', 'noida', 'gurugram', 'gurgaon', 'bengaluru', 'bangalore',
                'mumbai', 'pune', 'hyderabad', 'chennai', 'kolkata', 'jaipur', 'ahmedabad',
                'lucknow', 'indore', 'bhopal', 'kochi', 'kerala', 'uttar pradesh', 'tamil nadu',
                'faridabad', 'ghaziabad', 'chandigarh', 'patna', 'surat', 'vadodara',
                'visakhapatnam', 'bhubaneswar', 'guwahati', 'nagpur', 'mysuru', 'mangalore',
                'andhra pradesh', 'arunachal pradesh', 'assam', 'bihar', 'chhattisgarh',
                'goa', 'gujarat', 'haryana', 'himachal pradesh', 'jharkhand', 'karnataka',
                'madhya pradesh', 'maharashtra', 'manipur', 'meghalaya', 'mizoram',
                'nagaland', 'odisha', 'punjab', 'rajasthan', 'sikkim', 'telangana',
                'tripura', 'uttarakhand', 'west bengal', 'jammu', 'kashmir', 'ladakh',
                'puducherry', 'andaman', 'nicobar', 'lakshadweep')
NCR = re.compile(r'\b(?:new delhi|delhi|ncr|greater noida|noida|gurgaon|gurugram|faridabad|ghaziabad|iit[- ]delhi|iiit[- ]delhi|dtu|nsut|amity[- ]noida|ashoka university)\b', re.I)
PUNE_HUB = re.compile(r'\b(?:pune|pcmc|pimpri|hinjewadi)\b', re.I)
INDIAN_COLLEGE = re.compile(r'\b(?:iit|iiit|nit|iisc|iiser|iim|bits pilani|vit vellore|srm university|jadavpur university|anna university)\b', re.I)


def is_reference_repository(repo):
    name = str(repo.get('name') or '').lower()
    owner = str((repo.get('owner') or {}).get('login') or '').lower()
    description = str(repo.get('description') or '').lower()
    return bool((name and name == owner) or name.startswith('awesome')
                or re.search(r'(?:curated|collaborative) (?:collection|list)|(?:resource|resources) (?:collection|list)|collection of (?:resources|links)|list of (?:my |github )?stars|list of resources|auto.generated.*stars|automatically collected.*(?:repos|tools|papers|resources)', description))


def region_segment(profile):
    return _region_segment(str(profile.get('location') or ''),
                           str(profile.get('company') or ''), str(profile.get('bio') or ''))


@lru_cache(maxsize=20000)
def _region_segment(location, company, bio):
    country, basis = geography(location)
    location_countries = {geography(part.strip())[0] for part in re.split(r'[,/;|]|\band\b', location, flags=re.I)} - {'Unknown'}
    local_ncr = bool(NCR.search(location))
    if len(location_countries) > 1 or basis == 'multiple country locations' or (local_ncr and country not in ('India', 'Unknown')):
        return 'unknown'
    if local_ncr:
        return 'delhi_ncr'
    if country not in ('India', 'Unknown'):
        return 'international'  # A published current location outranks an alma mater.
    # A specific Indian city/state outranks a college mentioned elsewhere in the bio.
    if country == 'India' and any(re.search(r'\b'+re.escape(city)+r'\b', location, re.I)
                                  for city in INDIA_CITIES if city != 'india'):
        return 'india_other'
    context = ' '.join((location, company, bio))
    context_country, context_basis = geography(context)
    if context_basis == 'multiple country locations':
        return 'unknown'
    if NCR.search(context):
        return 'delhi_ncr' if context_country in ('India', 'Unknown') else 'unknown'
    if context_country not in ('India', 'Unknown') and INDIAN_COLLEGE.search(context):
        return 'unknown'
    if country == 'India' or context_country == 'India' or INDIAN_COLLEGE.search(context):
        return 'india_other'
    if context_country != 'Unknown':
        return 'international'
    return 'unknown'


def regional_priority(score, segment, prioritize_india=False, location=''):
    if not prioritize_india:
        return min(100, score), 0
    if segment == 'delhi_ncr' or (segment == 'india_other' and location and PUNE_HUB.search(str(location))):
        bonus = 10
    elif segment == 'india_other':
        bonus = 5
    else:
        bonus = 0
    return min(100, score+bonus), bonus


@lru_cache(maxsize=1)
def country_names():
    names = json.loads((Path(__file__).resolve().parents[1]/'config/countries.json').read_text())['countries']
    aliases = {value.lower(): value for value in names.values()}
    aliases.update({'united kingdom': 'United Kingdom', 'uk': 'United Kingdom', 'britain': 'United Kingdom',
                    'usa': 'United States', 'us': 'United States', 'u.s.a.': 'United States',
                    'south korea': 'South Korea', 'north korea': 'North Korea',
                    'türkiye': 'Turkey', 'méxico': 'Mexico', 'brasil': 'Brazil',
                    'czechia': 'Czech Republic', 'uae': 'United Arab Emirates'})
    return aliases


def days_since(value, now):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = (now-dt).days
        return days if days >= 0 else None
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=20000)
def geography(location):
    text = (location or '').lower().strip()
    if not text or text in ('earth', 'remote', 'worldwide', 'online'):
        return 'Unknown', 'unknown'
    spans, countries = [], set()
    for term, country in sorted(country_names().items(), key=lambda pair: -len(pair[0])):
        match = re.search(r'(?<!\w)'+re.escape(term)+r'(?!\w)', text)
        if match and not any(match.start() < end and match.end() > start for start, end in spans):
            spans.append(match.span())
            countries.add(country)
    if len(countries) == 1:
        return countries.pop(), 'explicit country name'
    if len(countries) > 1:
        return 'Unknown', 'multiple country locations'
    if any(re.search(r'\b'+re.escape(city)+r'\b', text) for city in INDIA_CITIES):
        return 'India', 'explicit location / city mapping'
    for country, terms in {
        'United States': ['united states', 'usa', 'new york', 'san francisco'],
        'United Kingdom': ['united kingdom', 'london', ' uk'],
        'Canada': ['canada', 'toronto', 'vancouver'], 'Germany': ['germany', 'berlin'],
        'Pakistan': ['pakistan', 'lahore', 'karachi'], 'Bangladesh': ['bangladesh', 'dhaka'],
        'Nigeria': ['nigeria', 'lagos'], 'Singapore': ['singapore'],
        'Brazil': ['brazil', 'brasil'], 'France': ['france', 'paris'],
        'Indonesia': ['indonesia'], 'Australia': ['australia', 'sydney'],
        'Nepal': ['nepal', 'kathmandu'], 'Sri Lanka': ['sri lanka'],
    }.items():
        if any(re.search(r'\b'+re.escape(term.strip())+r'\b', text) for term in terms):
            return country, 'explicit location / city mapping'
    return 'Unknown', 'unmapped location'


def assess(profile, evidence, now=None, activity_days=180, prioritize_india=False):
    now = now or datetime.now(timezone.utc)
    parts = {'hackathon': 0, 'agents': 0, 'gtm': 0, 'activity': 0, 'technology': 0}
    reasons, categories, active, technologies = [], set(), [], set()
    hack_verified, hack_candidate = False, False
    for e in evidence:
        repo, readme = e['repo'], e.get('readme', '')
        text = ' '.join(str(x or '') for x in (repo.get('name'), repo.get('description'),
                                               ' '.join(repo.get('topics', [])), readme[:20000])).lower()
        pushed_age = days_since(repo.get('pushed_at'), now)
        direct = (not is_reference_repository(repo) and e['relationship'] in ('owner', 'contributor') and not repo.get('fork')
                  and not repo.get('archived') and not repo.get('private')
                  and pushed_age is not None and pushed_age <= activity_days)
        # Owner project push is repository activity, not attributable personal activity.
        activity = e.get('activity_at') if e['relationship'] == 'contributor' else None
        if activity:
            active.append(activity)
        if re.search(HACK, text):
            hack_candidate = True
            # Require submission/event link and recent project creation, never just pushed_at.
            links = re.findall(r'https?://[^\s<>\)\]]+', readme)
            event_links = [url for url in links if re.search(r'(devpost\.com/software/|devfolio\.co/projects/|(?:mlh\.io|unstop\.com)/)', url, re.I)]
            age = days_since(repo.get('created_at'), now)
            if direct and event_links and age is not None and age <= 180:
                parts['hackathon'] = max(parts['hackathon'], 30 if age <= 90 else 20)
                hack_verified = True
                categories.add('hackathon')
                reasons.append({'component': 'hackathon', 'source': e['source_url'], 'submission_urls': event_links[:5],
                                'note': 'Recent project + submission link; participation inferred, not organizer-confirmed'})
        summary = ' '.join(str(x or '') for x in (repo.get('name'), repo.get('description'), ' '.join(repo.get('topics', [])))).lower()
        if direct and re.search(AGENTS, text):
            parts['agents'] = max(parts['agents'], 25 if re.search(AGENTS, summary) else 10)
            categories.add('agents')
            reasons.append({'component': 'agents', 'source': e['source_url'], 'note': 'Owned/contributed project context; code not manually audited'})
        if direct and re.search(GTM, text):
            parts['gtm'] = max(parts['gtm'], 20 if re.search(GTM, summary) else 10)
            categories.add('gtm')
        if direct and re.search(TECH, text):
            parts['technology'] = 10
            categories.add('ecosystem')
            technologies.update(re.findall(TECH, text))
    for value in active:
        age = days_since(value, now)
        if age is not None:
            parts['activity'] = max(parts['activity'], 15 if age <= 30 else 10 if age <= 90 else 5 if age <= 180 else 0)
    score = sum(parts.values())
    bio = ' '.join(str(profile.get(x) or '') for x in ('bio', 'company'))
    student = bool(re.search(r'\b(student|undergraduate|studying|b\.?(?:tech|sc)|university|college)\b', bio, re.I))
    if student:
        categories.add('students')
    country, country_basis = geography(profile.get('location'))
    segment = region_segment(profile)
    priority_score, regional_bonus = regional_priority(score, segment, prioritize_india, profile.get('location') or '')
    return {'score': score, 'priority': 'P1' if score >= 75 else 'P2' if score >= 50 else 'P3' if score >= 25 else 'Unqualified',
            'region_segment': segment, 'priority_score': priority_score,
            'regional_priority_bonus': regional_bonus,
            'components': parts, 'version': VERSION, 'categories': sorted(categories),
            'technologies': sorted(technologies),
            'country': country, 'country_basis': country_basis, 'student_evidence': student,
            'hackathon_evidence': hack_verified, 'hackathon_mention': hack_candidate,
            'hackathon_confidence': 'project/submission inference' if hack_verified else 'mention only' if hack_candidate else 'none',
            'last_active': max(active, default=None), 'reasons': reasons,
            'confidence': 'automated evidence; requires sampled review'}


def recompute_scores(store, run_id):
    """Offline recalibration; no API calls, contact changes or tracking changes."""
    import json
    from collections import defaultdict
    evidence = defaultdict(list)
    repos = {r['github_id']: r for r in store.rows('SELECT * FROM repositories')}
    for row in store.rows('SELECT * FROM evidence WHERE run_id=?', (run_id,)):
        repo = repos.get(row['repo_id'])
        if repo:
            evidence[row['github_id']].append({**row, 'repo': json.loads(repo['data']), 'readme': repo['readme']})
    updates = []
    config = json.loads(store.run(run_id)['config'])
    activity_days = config.get('activity_days', 180)
    for row in store.rows("SELECT d.github_id,d.profile FROM developers d JOIN run_developers rd USING(github_id) WHERE rd.run_id=? AND rd.assessment!='{}'", (run_id,)):
        assessment = assess(json.loads(row['profile']), evidence[row['github_id']], activity_days=activity_days,
                            prioritize_india=config.get('prioritize_india', True))
        updates.append((assessment['score'], assessment['priority'], json.dumps(assessment), run_id, row['github_id']))
    with store.transaction() as db:
        db.executemany('UPDATE run_developers SET score=?,priority=?,assessment=? WHERE run_id=? AND github_id=?', updates)
    return len(updates)
