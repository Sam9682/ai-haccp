# AI-HACCP Platform

## Objective

AI-HACCP is a serverless Food Safety Management Platform that automates HACCP compliance for restaurants. It provides temperature monitoring, product tracking, supplier management, and incident reporting through web interface, REST API, and AI integration via Model Context Protocol (MCP).

**Key Benefits:**
- 85% cost reduction vs traditional hosting
- Real-time compliance monitoring
- AI-powered natural language interface
- Multi-tenant architecture
- Automated cost tracking and reporting

## Remote MCP service (ChatGPT)

The platform includes a remote MCP server that lets an operator record temperatures, cleaning, and incidents in natural language from ChatGPT (web and, once validated, Android). It exposes 22 tools over HTTPS, authenticates users with OAuth 2.1, and derives the tenant and operator only from the access token. PostgreSQL row-level security isolates tenants. Writes are idempotent, and the audit log is hash-chained.

The server never supplies temperature limits. Limits come only from thresholds the user entered and confirmed.

### Documentation

| Document | Content |
|----------|---------|
| [docs/architecture.md](docs/architecture.md) | Topology, code layout, tenant context and RLS, OAuth flow, idempotency, audit hash chain |
| [docs/mcp-tools.md](docs/mcp-tools.md) | Reference for the 22 tools: scopes, Roles, inputs, outputs, error codes |
| [docs/chatgpt-instructions.md](docs/chatgpt-instructions.md) | Instructions and rules for the ChatGPT assistant |
| [docs/chatgpt-setup.md](docs/chatgpt-setup.md) | Add the connector, sign in, approve scopes, revoke access, Android status |
| [docs/deployment.md](docs/deployment.md) | Services, secrets, database roles, backups, restore drill, sizing, targets |

Configuration variables are documented in [.env.example](.env.example).

### Run and test

```bash
docker compose up -d                      # MCP stack (frontend-component (nginx), mcp-server, auth, api, postgres, migrate, backup)
docker compose --profile frontend up -d   # same, plus the legacy React frontend
make acceptance                           # acceptance suite T01-T24, REST regression, coverage
```

`make acceptance` needs Docker or `TEST_DATABASE_ADMIN_URL`. The legacy frontend only starts with the `frontend` Compose profile. The legacy REST API (service `api`) and the legacy stdio MCP server are unchanged.

### Android compatibility

Android compatibility is not claimed. It stays unconfirmed until the feasibility gate in [docs/feasibility/android-gate.md](docs/feasibility/android-gate.md) passes with a real end-to-end write.

### Shared submodule

The repository includes the `shared` Git submodule.

- Source: https://github.com/Sam9682/ai-swautomorph--shared.git
- Pinned commit: `a93854110a14212ac294b12e3abe5d46391fdee5`
- Its contents have not been audited. The new remote MCP code does not import from it. See [docs/feasibility/audit.md](docs/feasibility/audit.md).

### Regulatory compliance

Technical compliance does not establish regulatory compliance. Regulatory compliance of your HACCP plan and records must be validated independently, for example by your food safety authority or a qualified auditor.

## Installation & Configuration

The sections below describe the legacy web interface, REST API, and stdio MCP setup. For the remote MCP service, see [docs/deployment.md](docs/deployment.md).

### Prerequisites Check
```bash
# Verify Docker installation
docker --version
docker-compose --version

# If not installed, install Docker:
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
sudo usermod -aG docker $USER
```

### Automated Installation

1. **Clone and Deploy**:
```bash
git clone https://github.com/your-org/ai-haccp.git
cd ai-haccp
docker-compose up -d
```

2. **Verify Installation**:
```bash
# Check all services are running
docker-compose ps

# Verify API is accessible
curl -f http://localhost:8000/health || echo "API not ready, waiting..."

# Wait for database initialization
sleep 30
```

3. **Test Authentication**:
```bash
# Test login endpoint
curl -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@ai-automorph.com","password":"password"}'
```

### Configuration

**Environment Variables** (optional):
```bash
# Create .env file for custom configuration
cat > .env << EOF
DATABASE_URL=postgresql://haccp_user:haccp_password@db:5432/haccp_db
JWT_SECRET_KEY=your-secret-key-here
CORS_ORIGINS=http://localhost:3000,https://your-domain.com
EOF
```

**SSL/HTTPS Setup** (production):
```bash
# Place SSL certificates in ssl/ directory
mkdir -p ssl
# Copy your certificates:
# ssl/fullchain.pem
# ssl/privkey.pem

# Deploy with HTTPS
docker-compose -f docker-compose.yml -f docker-compose.https.yml up -d
```

### Access Points

- **Web Interface**: http://localhost:3000
- **API Documentation**: http://localhost:8000/docs
- **Health Check**: http://localhost:8000/health
- **Default Login**: admin@ai-automorph.com / password

### API Usage

**Authentication**:
```bash
# Get JWT token
TOKEN=$(curl -s -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@ai-automorph.com","password":"password"}' \
  | jq -r '.access_token')
```

**Core Operations**:
```bash
# Log temperature
curl -X POST http://localhost:8000/temperature-logs \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"location":"Freezer","temperature":-18.5,"equipment_id":"FREEZER_01"}'

# Create product
curl -X POST http://localhost:8000/products \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"Chicken Breast","category":"Meat","allergens":["None"]}'

# Report incident
curl -X POST http://localhost:8000/incidents \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title":"Temperature Deviation","description":"Freezer temperature above -15°C","severity":"High"}'
```

### MCP Integration (AI Interface)

**Setup MCP Server**:
```bash
# Install MCP dependencies
pip install mcp

# Configure MCP server
cat > mcp-config.json << EOF
{
  "server": {
    "command": "python",
    "args": ["-m", "ai_haccp.mcp_server"],
    "env": {
      "API_BASE_URL": "http://localhost:8000",
      "API_TOKEN": "$TOKEN"
    }
  }
}
EOF
```

**AI Commands** (via MCP):
- "Log temperature of -18°C in walk-in freezer"
- "Create new supplier for organic vegetables"
- "Report incident about contaminated batch"
- "Show today's temperature logs"
- "Generate compliance report for last week"

### Troubleshooting

**Common Issues**:
```bash
# Database connection issues
docker-compose logs db

# API not responding
docker-compose logs api

# Reset everything
docker-compose down -v
docker-compose up -d

# Check disk space
df -h

# Check memory usage
free -h
```

**Health Checks**:
```bash
# Verify all services
curl http://localhost:8000/health
curl http://localhost:3000

# Database connectivity
docker-compose exec db psql -U haccp_user -d haccp_db -c "SELECT 1;"
```

### Production Deployment

**AWS Lambda** (Serverless):
```bash
# Install serverless dependencies
pip install mangum boto3

# Deploy to AWS
aws lambda create-function --function-name ai-haccp \
  --runtime python3.11 \
  --handler app.handler \
  --zip-file fileb://deployment.zip
```

**Traditional Server**:
```bash
# Production compose file
docker-compose -f docker-compose.prod.yml up -d

# With monitoring
docker-compose -f docker-compose.prod.yml -f docker-compose.monitoring.yml up -d
```

The platform is now ready for use. All HACCP operations are accessible via web interface, REST API, and AI natural language commands through MCP integration.