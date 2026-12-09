"""Keyword (ATS) coverage of a job posting against the persona's point bank. Free and deterministic: no LLM.

check(jd, bank) -> {coverage_pct, matched, gaps, blockers, v}
  matched   skills-inventory items the posting names (any core item, any alias but a generic word), plus taxonomy terms an inventory item covers
  gaps      software terms the posting names (TECH_TERMS below, or the do-not-claim list) that the bank cannot cover
  blockers  gaps named in a requirements context (a "Requirements" / "Qualifications" / "Must have" section, or a line
            that says required / must), best effort
  coverage_pct = (matched + PRIOR_K*PRIOR_P) / (matched + gaps + PRIOR_K), None when the posting names no term at all;
              matched_n / total_n keep the raw counts

The result is stored on the job (Job.ats_coverage, Job.ats_report) by refresh_jobs(); `v` stamps the bank and the
taxonomy, so a row computed against an older bank is recomputed by the next refresh. Read by the apply list
(curator/plan.py), which ranks on fit and coverage together.
"""
import hashlib
import json
import logging
import re
from functools import lru_cache

from backend.analyzer.pick_tailor import _norm, _term_re

logger = logging.getLogger(__name__)

TAXONOMY_VERSION = 2
# Coverage shrinks toward a prior when a posting names few terms, so a posting with 3 terms all matched does not
# outrank one with 25 terms and 22 matched: (matched + K*P) / (matched + gaps + K). The raw counts stay in the report.
PRIOR_K = 4
PRIOR_P = 0.6
MAX_GAPS_STORED = 25

# group -> "Name|alias|alias". A form starting with "!" matches case-sensitively whatever its length (an ordinary
# English word otherwise: "Swift", "Spark"); a first form starting with "=" is the name only, never searched. Forms of 4 characters or fewer are case-sensitive anyway
# (pick_tailor._term_re). Only names a recruiter's keyword filter would look for; no soft skills, no generic words.
_TAXONOMY = {
    "Languages": [
        "Python", "Java", "JavaScript|JS|ECMAScript", "TypeScript", "C#|csharp", "C++|cpp", "=C|ANSI C|C programming|C/C++|embedded C",
        "Go|Golang", "Rust", "Ruby", "PHP", "Scala", "Kotlin", "!Swift|Swift UI|SwiftUI", "Objective-C", "Perl",
        "=R|R programming|RStudio", "MATLAB", "Haskell", "Elixir", "Erlang", "Clojure", "F#", "OCaml", "Lua",
        "Dart", "Groovy", "VB.NET", "COBOL", "Fortran", "Assembly language|assembly programming|!Assembly",
        "Bash|shell scripting|Bash scripting", "PowerShell", "SQL", "PL/SQL", "T-SQL", "Solidity", "Zig",
        "WebAssembly|Wasm", "Verilog|SystemVerilog", "VHDL",
    ],
    "Backend frameworks": [
        "Spring Boot|Spring Framework|Spring MVC|Spring Cloud", "Hibernate", "Django", "Flask", "FastAPI",
        "Ruby on Rails|!Rails", "Express.js|ExpressJS", "NestJS", "Node.js|NodeJS", "Laravel", "Symfony",
        ".NET|dotnet|.NET Core", "ASP.NET", "Entity Framework", "gRPC", "GraphQL", "!Apollo GraphQL|Apollo Server|Apollo Client", "Micronaut", "Quarkus",
        "Dropwizard", "Gin", "Phoenix framework", "Celery", "Thrift", "Protobuf|Protocol Buffers", "OpenAPI|Swagger",
        "WebSockets|WebSocket", "SOAP", "Deno", "Bun runtime",
    ],
    "Frontend": [
        "React|ReactJS|React.js", "Angular", "Vue|Vue.js|VueJS", "Svelte|SvelteKit", "Next.js|NextJS", "Nuxt",
        "Redux", "jQuery", "HTML|HTML5", "CSS|CSS3", "Sass|SCSS", "Tailwind|Tailwind CSS", "!Bootstrap", "Webpack",
        "Vite", "!Babel", "Storybook", "Material UI|MUI", "Ember.js|EmberJS", "Backbone.js", "D3.js|D3",
        "Three.js", "WebGL", "Figma", "WCAG|a11y|web accessibility", "Micro-frontends|micro frontends",
        "Server-side rendering|SSR",
    ],
    "Mobile": [
        "iOS", "Android", "React Native", "Flutter", "Xamarin", "Jetpack Compose", "UIKit", "Core Data",
        "Android SDK", "iOS SDK", "!Ionic", "Cordova", "Mobile development|mobile app development|mobile applications",
    ],
    "Cloud": [
        "AWS|Amazon Web Services", "Microsoft Azure|Azure", "Google Cloud|GCP|Google Cloud Platform", "Oracle Cloud|OCI",
        "IBM Cloud", "Alibaba Cloud", "DigitalOcean", "Heroku", "Vercel", "Netlify", "Cloudflare",
        "Amazon EC2|EC2", "Amazon S3|S3", "AWS Lambda|Lambda", "Amazon ECS|ECS", "Amazon EKS|EKS", "AWS Fargate|Fargate",
        "Amazon RDS|RDS", "Amazon DynamoDB|DynamoDB", "Amazon SQS|SQS", "Amazon SNS|SNS", "Amazon Kinesis|Kinesis",
        "AWS Glue", "Amazon Redshift|Redshift", "Amazon EMR|EMR", "Amazon Athena|Athena", "AWS CloudFormation|CloudFormation",
        "AWS CDK|CDK", "Amazon CloudWatch|CloudWatch", "AWS Step Functions|Step Functions", "Amazon SageMaker|SageMaker",
        "Amazon Bedrock|!Bedrock|AWS Bedrock", "Amazon Aurora|Aurora", "Amazon API Gateway", "Amazon VPC|VPC", "AWS IAM",
        "Azure Functions", "Azure DevOps", "Azure Kubernetes Service|AKS", "Azure SQL", "Azure Cosmos DB|Cosmos DB|CosmosDB",
        "Azure Data Factory", "Azure Service Bus", "Azure OpenAI", "Google Kubernetes Engine|GKE", "BigQuery",
        "Cloud Run", "Google Cloud Functions|Cloud Functions", "Pub/Sub", "Firebase", "Dataflow", "Serverless",
        "Multi-cloud|multicloud",
    ],
    "DevOps and infrastructure": [
        "Docker", "Kubernetes|K8s", "Helm", "Terraform", "Pulumi", "Ansible", "!Chef", "!Puppet", "Vagrant", "!Packer",
        "Jenkins", "GitHub Actions", "GitLab CI|GitLab", "CircleCI", "Travis CI", "Argo CD|ArgoCD", "Argo Workflows",
        "Spinnaker", "TeamCity", "Bamboo", "CI/CD|continuous integration|continuous delivery|continuous deployment",
        "Git", "Bitbucket", "Linux", "Unix", "Windows Server", "Nginx", "Apache HTTP Server|Apache httpd", "HAProxy",
        "!Envoy", "Istio", "Linkerd", "Service mesh", "!Consul", "HashiCorp Vault|!Vault", "!Nomad", "Prometheus",
        "Grafana", "Datadog", "New Relic", "Splunk", "ELK|ELK stack|Elastic Stack", "Kibana", "Logstash",
        "OpenTelemetry", "Jaeger", "PagerDuty", "Sentry", "Dynatrace", "AppDynamics", "Site reliability engineering|SRE",
        "Infrastructure as code|IaC", "GitOps", "Load balancing|load balancers", "CDN", "DNS", "TCP/IP", "HTTP/2",
        "Networking protocols", "Virtualization|VMware", "Containers|containerization", "Chaos engineering",
        "Bazel", "!Maven", "Gradle", "npm", "!Yarn", "!Makefile", "CMake",
    ],
    "Databases": [
        "PostgreSQL|Postgres", "MySQL", "MariaDB", "Microsoft SQL Server|SQL Server|MSSQL", "Oracle Database|Oracle DB|!Oracle",
        "SQLite", "MongoDB|Mongo", "Cassandra", "Redis", "Memcached", "Elasticsearch|Elastic Search", "OpenSearch",
        "Solr", "Neo4j", "Couchbase", "CouchDB", "HBase", "ScyllaDB", "CockroachDB", "TiDB", "Spanner",
        "Bigtable", "ClickHouse", "!Druid", "Pinot", "InfluxDB", "TimescaleDB", "Snowflake", "Databricks",
        "Teradata", "Vertica", "Supabase", "PlanetScale", "pgvector", "Pinecone", "Weaviate", "Milvus", "Qdrant",
        "ChromaDB|Chroma", "FAISS", "NoSQL", "Graph databases|graph database", "Database sharding|sharding", "Stored procedures",
    ],
    "Data and streaming": [
        "Apache Kafka|Kafka", "RabbitMQ", "ActiveMQ", "Apache Pulsar|!Pulsar", "NATS", "ZeroMQ", "Amazon MQ",
        "Apache Spark|PySpark|Spark SQL|!Spark", "Apache Flink|Flink", "Apache Beam", "Hadoop", "Hive", "Presto",
        "Trino", "Apache Airflow|Airflow", "Dagster", "!Prefect", "dbt", "Luigi", "Apache NiFi|NiFi",
        "Fivetran", "Airbyte", "Informatica", "Talend", "SSIS", "ETL|ELT", "Data warehouse|data warehousing",
        "Data lake|data lakehouse|lakehouse", "Delta Lake", "Apache Iceberg|!Iceberg", "Parquet", "Avro",
        "Stream processing|streaming data", "Batch processing", "Change data capture", "!pandas|!Pandas", "NumPy",
        "Polars", "Tableau", "Power BI", "!Looker", "Metabase", "!Superset|Apache Superset", "Jupyter", "Excel VBA|VBA",
    ],
    "AI and ML": [
        "Machine learning|ML", "Deep learning", "PyTorch", "TensorFlow", "Keras", "JAX", "scikit-learn|sklearn",
        "XGBoost", "LightGBM", "Hugging Face|HuggingFace|Transformers library", "LLMs|LLM|large language models|large language model",
        "Generative AI|GenAI|Gen AI", "RAG|retrieval-augmented generation|retrieval augmented generation",
        "LangChain", "LangGraph", "LlamaIndex", "Semantic Kernel", "AutoGen", "CrewAI", "DSPy",
        "OpenAI API|OpenAI", "Anthropic|Claude", "!Gemini", "!Llama", "!Mistral", "vLLM", "TensorRT", "ONNX",
        "Triton Inference Server", "CUDA", "MLflow", "Kubeflow", "Weights & Biases|W&B", "Ray", "MLOps", "LLMOps",
        "Computer vision", "OpenCV", "NLP|natural language processing", "Speech recognition|ASR", "Reinforcement learning",
        "RLHF", "Model fine-tuning|LLM fine-tuning|fine-tuning LLMs|fine-tuning models", "LoRA", "Embeddings", "Vector databases|vector database|vector search",
        "Prompt engineering", "AI agents|agentic|agentic AI", "Model Context Protocol|MCP", "Recommender systems|recommendation systems",
        "Feature engineering", "Feature store", "Model serving", "Model training", "Distributed training",
        "Statistical modeling", "A/B testing", "Time series", "Anomaly detection",
    ],
    "Embedded, systems and hardware": [
        "Embedded systems|embedded software|embedded C|embedded Linux", "Firmware", "RTOS|FreeRTOS|Zephyr", "Microcontrollers|MCU|MCUs",
        "ARM Cortex|!ARM", "RISC-V", "x86", "FPGA", "ASIC", "SoC", "Device drivers|kernel drivers", "Linux kernel",
        "Bootloader|U-Boot", "BSP|board support package", "Yocto", "Buildroot", "I2C", "SPI", "UART", "CAN bus",
        "PCIe", "USB", "Ethernet", "Bluetooth|BLE|Bluetooth Low Energy", "Zigbee", "LoRaWAN", "!Wi-Fi|WiFi",
        "Oscilloscope", "Logic analyzer", "JTAG", "DSP|digital signal processing", "Signal processing",
        "Compilers|compiler", "LLVM", "GCC", "Clang", "Static analysis", "Operating systems|operating system internals|OS internals",
        "Kernel development", "Hypervisor", "Virtual machines", "Memory management", "Multithreading|multi-threading",
        "Concurrency|concurrent programming", "Lock-free", "SIMD", "GPU programming", "HPC|high-performance computing", "MPI", "OpenMP",
        "Robotics", "ROS|ROS2", "Autonomous vehicles|autonomous driving", "Sensor fusion", "Lidar", "AUTOSAR",
        "Simulink", "PLC", "SCADA", "IoT|Internet of Things", "Hardware design", "PCB", "Schematic", "EDA tools",
        "Silicon validation", "Post-silicon", "Pre-silicon", "Performance profiling",
    ],
    "Security": [
        "Cybersecurity|cyber security", "Application security|AppSec", "Penetration testing|pen testing|pentest", "OWASP",
        "SAST", "DAST", "Threat modeling", "Vulnerability management", "SIEM", "SOC 2|SOC2", "ISO 27001",
        "PCI DSS|PCI-DSS|PCI", "HIPAA", "GDPR", "FedRAMP", "NIST", "Zero trust", "Cryptography|encryption", "PKI",
        "TLS|SSL", "OAuth|OAuth 2.0|OAuth2", "OpenID Connect|OIDC", "SAML", "JWT", "SSO|single sign-on", "Okta",
        "Active Directory", "Microsoft Entra ID|Entra ID|Azure AD", "IAM|identity and access management",
        "Kerberos", "Two-factor authentication|2FA|MFA|multi-factor authentication", "Firewalls|firewall",
        "Intrusion detection|IDS", "Malware analysis", "Reverse engineering", "Incident response", "DevSecOps",
        "Security clearance", "CrowdStrike", "Snyk", "Burp Suite",
    ],
    "Testing": [
        "Unit testing|unit tests", "Integration testing|integration tests", "End-to-end testing|E2E", "JUnit", "TestNG",
        "pytest", "Jest", "!Mocha", "!Jasmine", "Cypress", "Playwright", "Selenium", "Appium", "!Cucumber",
        "TDD|test-driven development", "BDD|behavior-driven development", "Load testing|performance testing",
        "JMeter", "Gatling", "Locust", "Postman", "Mockito", "xUnit|NUnit", "Test automation|automated testing",
        "Contract testing|Pact", "Fuzzing|fuzz testing",
    ],
    "Architecture and practices": [
        "Microservices|microservice", "Distributed systems|distributed system", "Event-driven architecture|event-driven",
        "REST|RESTful|REST APIs|REST API", "System design", "Domain-driven design|DDD", "CQRS", "Event sourcing",
        "Service-oriented architecture|SOA", "Message queues|message queue", "Caching", "Rate limiting",
        "API gateway", "Low-latency|low latency", "High-frequency trading|HFT", "Data structures|algorithms",
        "Object-oriented programming|OOP|object-oriented design", "Functional programming", "Design patterns",
        "!SOLID|SOLID principles", "Agile|Scrum", "Kanban", "Jira", "Confluence", "Code review|code reviews", "Monorepo",
        "Feature flags", "Blue-green deployment|canary deployment|canary releases", "SLOs|SLIs", "Observability",
        "Consensus algorithms|Raft|Paxos", "Blockchain", "Web3", "Smart contracts", "Ethereum",
    ],
    "Domains and platforms": [
        "Ad tech|AdTech",
        "EHR|electronic health records", "HL7|FHIR", "Salesforce development|Salesforce CRM|Salesforce Apex", "SAP", "ServiceNow",
        "!Unity|Unity3D", "Unreal Engine|!Unreal", "Game development|game engine", "AR/VR|augmented reality|virtual reality",
        "Video streaming|video encoding|FFmpeg", "Search ranking|information retrieval", "Geospatial|GIS",
        "Telecommunications|5G|LTE", "SharePoint", "Dynamics 365", "Power Apps|PowerApps", "Power Automate",
        "Mainframe", "z/OS",
    ],
    "Tools and environments": [
        "Visual Studio", "VS Code", "IntelliJ", "Xcode", "Android Studio", "!Eclipse", "Vim",
        "Kafka Connect", "ZooKeeper", "!Electron", "Chrome extensions|browser extension", "PWA|progressive web app",
        "Webflow", "WordPress", "Drupal", "Contentful", "Strapi", "Headless CMS",
    ],
}


def _parse():
    out = []
    for group, entries in _TAXONOMY.items():
        for e in entries:
            forms = [f.strip() for f in e.split("|") if f.strip()]
            name = forms[0].lstrip("!=")
            if forms[0].startswith("="):      # a name only, never searched ("C", "R")
                forms = forms[1:]
            out.append({"name": name, "group": group, "forms": forms})
    return out


TECH_TERMS = _parse()


# Names that are also a sentence's first word ("Go above and beyond"): not counted there before a lowercase word.
_SENTENCE_START_WORDS = {"Go"}


@lru_cache(maxsize=4096)
def _re(form: str):
    """Whole-word pattern; a leading "!" makes it case-sensitive."""
    if form in _SENTENCE_START_WORDS:
        return re.compile(r"(?<![A-Za-z0-9])(?<![.!?:]\s)(?<!^)" + re.escape(form) + r"(?![A-Za-z0-9+#])"
                          r"|(?<=[.!?:]\s)" + re.escape(form) + r"(?![A-Za-z0-9+#])(?!\s+[a-z])"
                          r"|^" + re.escape(form) + r"(?![A-Za-z0-9+#])(?!\s+[a-z])", re.M)
    if form.startswith("!"):
        t = form[1:].strip()
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9+#])")
    return _term_re(form)


def _first(text: str, forms, low: str = None) -> int:
    """Earliest position of any form in `text`, or -1. `low` (text.lower()) skips the regex for a form that is
    not even a substring."""
    best = -1
    for f in forms:
        if low is not None and f.lstrip("!").lower() not in low:
            continue
        m = _re(f).search(text)
        if m and (best < 0 or m.start() < best):
            best = m.start()
    return best


def _inv_forms(item: dict) -> list:
    return [item["name"], *(item.get("aliases") or [])]


# Inventory aliases that are ordinary words in a posting ("testing", "security", "database", "identity"): the bank
# keeps them for tailoring, but a posting naming them says nothing about a keyword match, so the scan skips them.
GENERIC_FORMS = {
    "database", "databases", "testing", "tests", "automated tests", "security", "identity", "integrations",
    "messaging", "middleware", "permissions", "access control", "access controls", "permission checks", "metrics",
    "monitoring", "alerting", "reliability", "automation", "process automation", "backend", "frontend", "front-end",
    "server-side", "web apps", "web applications", "ai tools", "cursor", "codex", "grounding", "hallucination",
    "hallucinations", "pdf", "pdfs", "privacy", "sensitive data", "api endpoints", "api-first", "embedding",
    "slack", "data model", "data models", "schema changes", "pull requests", "indexing", "performance tuning",
    "authentication", "authorization", "algorithms", "web api", "web apis", "api development",
}


def _scan_forms(item: dict) -> list:
    """The forms of an inventory item the posting scan looks for: none for an item marked core: false (domains and
    soft areas: "Fintech", "Backend development", "Code review"), and no generic word."""
    if item.get("core") is False:
        return []
    return [f for f in _inv_forms(item) if _norm(f) not in GENERIC_FORMS]


def _inventory_index(inventory: list) -> dict:
    """{normalised form: inventory item}. A taxonomy term is covered when one of its forms is exactly one of an
    item's forms; a form only found inside a longer term ("AWS" in "AWS Glue") does not cover it."""
    idx = {}
    for item in inventory or []:
        for f in _inv_forms(item):
            idx.setdefault(_norm(f), item)
    return idx


def bank_stamp(bank: dict) -> str:
    """A short hash of what the check reads from the bank, plus the taxonomy version."""
    b = bank or {}
    raw = json.dumps([TAXONOMY_VERSION, b.get("skills_inventory") or [], b.get("do_not_claim") or []],
                     sort_keys=True, default=str)
    return f"t{TAXONOMY_VERSION}-" + hashlib.sha1(raw.encode()).hexdigest()[:10]


# ── Requirements context ─────────────────────────────────────────────────────

_REQ_HEAD = re.compile(r"\b(requirements?|qualifications?|must[\s-]haves?|what you(?:'|’)?ll need|what you need|"
                       r"what you bring|you have|you bring|skills|experience|who you are|about you)\b", re.I)
_SOFT_HEAD = re.compile(r"\b(preferred|nice[\s-]to[\s-]have|bonus|plus|desired|ideally|benefits|perks|about us|"
                        r"about the company|responsibilities|what you(?:'|’)?ll do|the role|compensation|salary|"
                        r"equal opportunity)\b", re.I)
_REQ_LINE = re.compile(r"\b(required|requirement|must|minimum|at least|proficien\w*|strong (?:experience|knowledge)|"
                       r"\d+\+?\s*years?)\b", re.I)
_SOFT_LINE = re.compile(r"\b(preferred|nice to have|a plus|bonus|desired|ideally|familiarity)\b", re.I)


def _segments(jd: str) -> list:
    """Lines and bullets, split into sentences."""
    parts = re.split(r"\n+|\s*[•▪●◦]\s*", jd or "")
    out = []
    for p in parts:
        out.extend(s.strip() for s in re.split(r"(?<=[.;!?])\s+", p) if s.strip())
    return out


def requirement_text(jd: str) -> str:
    """The parts of a posting that state requirements, best effort."""
    keep, section = [], None
    for seg in _segments(jd):
        heading = len(seg) <= 70 and (seg.endswith(":") or not re.search(r"[.,;]", seg)) and len(seg.split()) <= 8
        if heading and _SOFT_HEAD.search(seg) and not re.search(r"\bminimum\b", seg, re.I):
            section = "soft"
            continue
        if heading and _REQ_HEAD.search(seg):
            section = "req"
            continue
        if _SOFT_LINE.search(seg):
            continue
        if section == "req" or _REQ_LINE.search(seg):
            keep.append(seg)
    return "\n".join(keep)


# ── The check ────────────────────────────────────────────────────────────────

def check(jd: str, bank: dict, company: str = "") -> dict:
    """See the module doc. A term that is the hiring company's own name ("Datadog" at Datadog) is not a gap."""
    jd = jd or ""
    bank = bank or {}
    inventory = bank.get("skills_inventory") or []
    dnc = [str(x) for x in bank.get("do_not_claim") or [] if str(x).strip()]
    idx = _inventory_index(inventory)

    low = jd.lower()
    matched: dict = {}     # inventory name -> first position
    for item in inventory:
        at = _first(jd, _scan_forms(item), low)
        if at >= 0:
            matched.setdefault(item["name"], at)

    def doubtful(forms):
        return next((d for d in dnc if any(_norm(d) == _norm(f.lstrip("!")) for f in forms)), None)

    gaps: dict = {}        # term name -> (position, forms)
    for t in TECH_TERMS:
        at = _first(jd, t["forms"], low)
        if at < 0 or (company and _first(company, t["forms"]) >= 0):
            continue
        if doubtful(t["forms"]):
            gaps.setdefault(t["name"], (at, t["forms"]))
            continue
        item = next((idx[_norm(f.lstrip("!"))] for f in t["forms"] if _norm(f.lstrip("!")) in idx), None)
        if item is not None:
            matched.setdefault(item["name"], at)
        else:
            gaps.setdefault(t["name"], (at, t["forms"]))
    # do-not-claim terms the taxonomy does not name
    for d in dnc:
        if not any(_norm(d) == _norm(n) for n in gaps):
            at = _first(jd, [d], low)
            if at >= 0 and not any(_norm(d) == _norm(n) for n in matched):
                gaps.setdefault(d, (at, [d]))

    req = requirement_text(jd)
    blockers = [n for n, (_, forms) in sorted(gaps.items(), key=lambda kv: kv[1][0]) if _first(req, forms) >= 0]
    m_names = [n for n, _ in sorted(matched.items(), key=lambda kv: kv[1])]
    g_names = [n for n, _ in sorted(gaps.items(), key=lambda kv: kv[1][0])]
    total = len(m_names) + len(g_names)
    return {"coverage_pct": smoothed(len(m_names), total),
            "matched_n": len(m_names), "total_n": total,
            "matched": m_names, "gaps": g_names, "blockers": blockers, "v": bank_stamp(bank)}


def smoothed(matched: int, total: int):
    """Coverage percent shrunk toward PRIOR_P by PRIOR_K pseudo-terms; None when no term was found."""
    if not total:
        return None
    return round(100 * (matched + PRIOR_K * PRIOR_P) / (total + PRIOR_K))


# ── Persistence ──────────────────────────────────────────────────────────────

def account_bank(db) -> dict:
    from backend.models.db import Persona
    p = db.query(Persona).first()
    return (p.resume_bank or {}) if p else {}


def apply_to_job(job, bank: dict) -> None:
    """Compute and store the check on one job (no commit). A job without a description is left unset."""
    text = job.description or ""
    if not text.strip() or not (bank or {}).get("skills_inventory"):
        job.ats_coverage, job.ats_report = None, None
        return
    r = check(text, bank, job.company or "")
    job.ats_coverage = r["coverage_pct"]
    job.ats_report = {**r, "gaps": r["gaps"][:MAX_GAPS_STORED]}


def refresh_jobs(db, statuses=("new", "saved"), force: bool = False, batch: int = 200) -> int:
    """Compute the check for the account's jobs in `statuses` that have a description and no report for the
    current bank (or every one with `force`). Commits per batch; returns the number of jobs written."""
    from backend.models.db import Job
    bank = account_bank(db)
    if not bank.get("skills_inventory"):
        return 0
    stamp = bank_stamp(bank)
    rows = (db.query(Job.id, Job.ats_report).filter(Job.status.in_(list(statuses)), Job.description.isnot(None))
            .all())
    todo = [i for i, rep in rows if force or not isinstance(rep, dict) or rep.get("v") != stamp]
    for k in range(0, len(todo), batch):
        for job in db.query(Job).filter(Job.id.in_(todo[k:k + batch])).all():
            apply_to_job(job, bank)
        db.commit()
    return len(todo)
