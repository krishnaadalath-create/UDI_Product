# Local development

Prerequisites: Python 3.11+, Node 20+. (PostgreSQL is the target database; SQLite works for local/dev.)

## Backend
```bash
cd backend
pip install -r requirements.txt
export UDI_DATABASE_URL=sqlite:///udi.db            # or postgresql+psycopg://...
export UDI_ADMIN_PASSWORD='choose-a-long-password'  # >= 12 chars
python -m alembic upgrade head
python -m udi.platform.bootstrap acme "Acme Corp" admin@acme.com   # org + DEV/TEST/PROD + admin
export UDI_JWT_SECRET='<random string, 32+ chars>'
export UDI_SECRETS_KEY=$(python -c "from udi.platform.secrets_store import EncryptedDbSecrets as E; print(E.generate_key())")
python -m uvicorn udi.api.main:app --port 8000
python -m udi.worker            # in another terminal (same env); run several for more capacity
# no workers? set UDI_INLINE_WORKER=1 on the API to run jobs in-process (dev only)
# optional: export UDI_REDIS_URL=redis://localhost:6379/0 to use Redis instead of the SQL queue
python -m pytest                                    # 83 tests
```
## Frontend
```bash
cd frontend
npm install
npm run dev        # http://localhost:5173, proxies /api -> http://127.0.0.1:8000 (override: UDI_API_URL)
npm test           # unit tests (graph model)
npm run typecheck && npm run build
```
## First run walk-through
1. Sign in as the bootstrap admin. 2. Connections -> New connection (e.g. `csv`) -> Configure environments ->
add setting `base_dir` for DEV -> Save -> Test. 3. Integrations -> New -> drag Sources/Join/Target onto the canvas,
configure in the Properties panel, connect ports -> Save draft -> Validate -> Publish -> Deploy (DEV) -> Run.

## Secure Agent
```
python -m udi.agent keygen-server        # prints UDI_AGENT_SIGNING_KEY=...; export it on the API and every worker
python -m udi.agent enroll --url http://127.0.0.1:8000 --token <token> --name plant-1
python -m udi.agent run
```
See docs/SECURE_AGENT.md.
