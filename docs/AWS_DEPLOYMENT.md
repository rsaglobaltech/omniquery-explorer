# Despliegue de OmniQuery como API REST en AWS (provider OpenAI + OpenAPI para LLM)

Guía paso a paso para desplegar el adaptador HTTP de OmniQuery (`omniquery-web`, FastAPI/uvicorn)
como **API REST en AWS**, usando **OpenAI** como proveedor LLM, y exponiendo el **esquema OpenAPI**
(`/openapi.json`) para que un LLM consuma la API por *function calling* / GPT Actions.

Dos rutas de despliegue:

- **Ruta A — AWS App Runner** (la más rápida; sin gestionar red/ALB). Recomendada para empezar.
- **Ruta B — ECS Fargate + ALB** (producción; control fino de red, autoscaling, TLS, WAF).

Ambas parten de la **misma imagen** publicada en ECR. La imagen ya existe (`Dockerfile` del repo):
arranca `omniquery-web` en el puerto `8000`, corre como uid 1000, escribe en `/data`, trae
`HEALTHCHECK` sobre `/health`.

---

## 0. Arquitectura objetivo

```
                 Internet
                    │ HTTPS
                    ▼
   ┌──────────────────────────────────┐
   │  App Runner  (Ruta A)            │   ó   ALB + ACM (Ruta B)
   │   ó  ALB → ECS Fargate (Ruta B) │
   └───────────────┬──────────────────┘
                   │ :8000  /ask /optimize /openapi.json /health
                   ▼
        OmniQuery container (ECR image)
           │            │              │
           ▼            ▼              ▼
   OpenAI API   RDS Postgres     DB analizada
   (LLM)        (persistencia)   (target read-only)
                   │
                   ▼
        Secrets Manager  (OPENAI key, WEB_API_KEYS, URLs DB)
        CloudWatch Logs / X-Ray (ADOT) para observabilidad
```

---

## 1. Prerrequisitos

```bash
aws --version           # AWS CLI v2
aws sts get-caller-identity   # confirma cuenta + permisos
docker --version
```

Variables de trabajo (ajusta):

```bash
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export APP=omniquery
export ECR_REPO=$APP
export IMAGE_TAG=0.2.0
export ECR_URI=$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPO
```

Permisos IAM necesarios para tu usuario: ECR, App Runner *o* ECS+EC2(VPC)+ELB, IAM (crear roles),
Secrets Manager, RDS (si usas Postgres), Logs.

---

## 2. Construir y publicar la imagen en ECR

```bash
# 2.1 Crear el repositorio ECR (una vez)
aws ecr create-repository \
  --repository-name $ECR_REPO \
  --image-scanning-configuration scanOnPush=true \
  --region $AWS_REGION

# 2.2 Login de Docker contra ECR
aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin \
    $AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com

# 2.3 Build (amd64 — App Runner y Fargate por defecto son x86_64)
docker build --platform linux/amd64 -t $APP:$IMAGE_TAG .

# 2.4 Tag + push
docker tag $APP:$IMAGE_TAG $ECR_URI:$IMAGE_TAG
docker tag $APP:$IMAGE_TAG $ECR_URI:latest
docker push $ECR_URI:$IMAGE_TAG
docker push $ECR_URI:latest
```

> Alternativa CI: el repo ya publica imágenes multi-arch a GHCR. Puedes replicar a ECR con
> `docker buildx imagetools` o un job que copie GHCR→ECR. Para AWS, ECR evita egress y latencia de pull.

---

## 3. Secretos (AWS Secrets Manager)

Nunca pongas la API key de OpenAI ni `WEB_API_KEYS` en texto plano. Crea secretos:

```bash
# 3.1 Clave de OpenAI
aws secretsmanager create-secret --name $APP/openai-api-key \
  --secret-string 'sk-...' --region $AWS_REGION

# 3.2 API keys del propio OmniQuery (auth de la API REST, header X-API-Key)
aws secretsmanager create-secret --name $APP/web-api-keys \
  --secret-string 'prod-key-1,prod-key-2' --region $AWS_REGION

# 3.3 URL de la DB de persistencia (RDS, ver §4)
aws secretsmanager create-secret --name $APP/persist-db-url \
  --secret-string 'postgresql+asyncpg://omni:PWD@<rds-endpoint>:5432/omniquery' \
  --region $AWS_REGION

# 3.4 (Opcional) URL por defecto de la DB a analizar
aws secretsmanager create-secret --name $APP/database-url \
  --secret-string 'postgresql+asyncpg://reader:PWD@<host>:5432/appdb' \
  --region $AWS_REGION
```

Guarda los ARNs que devuelve cada comando; se referencian en la task definition / App Runner.

---

## 4. Persistencia: RDS Postgres (recomendado en prod)

Por defecto OmniQuery persiste en SQLite bajo `/data`. En AWS los contenedores son efímeros, así
que usa **RDS Postgres** para sesiones/queries/reports (las migraciones Alembic corren al arrancar).

```bash
aws rds create-db-instance \
  --db-instance-identifier $APP-persist \
  --engine postgres --engine-version 16 \
  --db-instance-class db.t4g.micro \
  --allocated-storage 20 \
  --master-username omni \
  --master-user-password 'CHANGE_ME_STRONG' \
  --db-name omniquery \
  --no-publicly-accessible \
  --vpc-security-group-ids <sg-db> \
  --region $AWS_REGION
```

Pon `PERSIST_DATABASE_URL=postgresql+asyncpg://omni:...@<endpoint>:5432/omniquery` (secreto §3.3).
El Security Group de RDS debe permitir el puerto 5432 **solo** desde el SG del servicio (App Runner
VPC connector o el SG de Fargate). Nada de `0.0.0.0/0`.

> Si solo haces una PoC, puedes saltarte RDS y dejar SQLite; perderás historial al reiniciar.

---

## 5. Variables de entorno (provider OpenAI)

| Variable | Valor | Notas |
|---|---|---|
| `ENVIRONMENT` | `production` | Fuerza que `WEB_API_KEYS` sea obligatorio. |
| `LLM_PROVIDER` | `openai` | Selecciona el adaptador OpenAI. |
| `LLM_MODEL` | `gpt-4o-mini` (u otro) | Modelo OpenAI. |
| `LLM_OPENAI_API_KEY` | *(secreto)* | Inyectado desde Secrets Manager. |
| `LLM_EMBEDDING_MODEL` | `text-embedding-3-small` | Si usas el schema linker semántico. |
| `WEB_API_KEYS` | *(secreto)* | Allowlist de claves para `X-API-Key`. |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8000` | Bind del contenedor. |
| `WEB_RATE_LIMIT_PER_MINUTE` | `60` | Por-pod; usa gateway para cuota global. |
| `WEB_CORS_ORIGINS` | tu dominio | Restringe en prod, no `*`. |
| `PERSIST_DATABASE_URL` | *(secreto)* | RDS Postgres. |
| `DATABASE_URL` | *(secreto, opcional)* | DB por defecto a analizar. |
| `COST_EXPLAIN_ENABLED` | `true` | Activa el gate EXPLAIN contra DBs grandes. |
| `OBS_OTEL_ENABLED` | `true` | Trazas → ADOT/X-Ray (§10). |
| `OBS_OTEL_ENDPOINT` | `http://localhost:4318/v1/traces` | Sidecar ADOT. |

---

## Ruta A — AWS App Runner (la más rápida)

App Runner gestiona load balancer, TLS, autoscaling y health checks por ti. Ideal para empezar.

### A.1 Rol de acceso a ECR

```bash
cat > apprunner-ecr-trust.json <<'JSON'
{ "Version":"2012-10-17","Statement":[{"Effect":"Allow",
  "Principal":{"Service":"build.apprunner.amazonaws.com"},
  "Action":"sts:AssumeRole"}]}
JSON

aws iam create-role --role-name AppRunnerECRAccessRole \
  --assume-role-policy-document file://apprunner-ecr-trust.json
aws iam attach-role-policy --role-name AppRunnerECRAccessRole \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSAppRunnerServicePolicyForECRAccess
```

### A.2 Rol de instancia (leer secretos)

Crea `AppRunnerInstanceRole` con `trust` a `tasks.apprunner.amazonaws.com` y una policy que permita
`secretsmanager:GetSecretValue` sobre los ARNs de §3.

### A.3 Crear el servicio

Define `apprunner-service.json`:

```json
{
  "ServiceName": "omniquery-api",
  "SourceConfiguration": {
    "AuthenticationConfiguration": {
      "AccessRoleArn": "arn:aws:iam::ACCOUNT:role/AppRunnerECRAccessRole"
    },
    "AutoDeploymentsEnabled": true,
    "ImageRepository": {
      "ImageIdentifier": "ECR_URI:0.2.0",
      "ImageRepositoryType": "ECR",
      "ImageConfiguration": {
        "Port": "8000",
        "RuntimeEnvironmentVariables": {
          "ENVIRONMENT": "production",
          "LLM_PROVIDER": "openai",
          "LLM_MODEL": "gpt-4o-mini",
          "COST_EXPLAIN_ENABLED": "true"
        },
        "RuntimeEnvironmentSecrets": {
          "LLM_OPENAI_API_KEY": "arn:aws:secretsmanager:...:omniquery/openai-api-key",
          "WEB_API_KEYS": "arn:aws:secretsmanager:...:omniquery/web-api-keys",
          "PERSIST_DATABASE_URL": "arn:aws:secretsmanager:...:omniquery/persist-db-url"
        }
      }
    }
  },
  "InstanceConfiguration": {
    "Cpu": "1024", "Memory": "2048",
    "InstanceRoleArn": "arn:aws:iam::ACCOUNT:role/AppRunnerInstanceRole"
  },
  "HealthCheckConfiguration": {
    "Protocol": "HTTP", "Path": "/health",
    "Interval": 10, "Timeout": 5, "HealthyThreshold": 1, "UnhealthyThreshold": 3
  }
}
```

```bash
aws apprunner create-service --cli-input-json file://apprunner-service.json --region $AWS_REGION
```

### A.4 Acceso a RDS desde App Runner
Para alcanzar RDS privada, crea un **VPC Connector** y añádelo en `NetworkConfiguration.EgressConfiguration`.
Si RDS es pública (no recomendado), basta el SG.

App Runner devuelve una URL HTTPS (`https://xxxx.region.awsapprunner.com`). **Listo.** Salta a §8 (smoke test).

---

## Ruta B — ECS Fargate + ALB (producción)

Más piezas, más control. Resumen: ECR (hecho) → roles → log group → task definition → ALB +
target group → service → autoscaling → TLS.

### B.1 Roles IAM
- **execution role** (`ecsTaskExecutionRole`): `AmazonECSTaskExecutionRolePolicy` + permiso
  `secretsmanager:GetSecretValue` sobre los ARNs de §3 (para inyectar secretos al arrancar).
- **task role**: permisos de runtime (p.ej. `xray:PutTraceSegments` si usas ADOT).

### B.2 Log group

```bash
aws logs create-log-group --log-group-name /ecs/$APP --region $AWS_REGION
```

### B.3 Task definition `taskdef.json`

```json
{
  "family": "omniquery",
  "networkMode": "awsvpc",
  "requiresCompatibilities": ["FARGATE"],
  "cpu": "1024", "memory": "2048",
  "executionRoleArn": "arn:aws:iam::ACCOUNT:role/ecsTaskExecutionRole",
  "taskRoleArn": "arn:aws:iam::ACCOUNT:role/omniqueryTaskRole",
  "containerDefinitions": [
    {
      "name": "omniquery",
      "image": "ECR_URI:0.2.0",
      "essential": true,
      "portMappings": [{ "containerPort": 8000, "protocol": "tcp" }],
      "environment": [
        { "name": "ENVIRONMENT", "value": "production" },
        { "name": "LLM_PROVIDER", "value": "openai" },
        { "name": "LLM_MODEL", "value": "gpt-4o-mini" },
        { "name": "COST_EXPLAIN_ENABLED", "value": "true" }
      ],
      "secrets": [
        { "name": "LLM_OPENAI_API_KEY", "valueFrom": "arn:aws:secretsmanager:...:omniquery/openai-api-key" },
        { "name": "WEB_API_KEYS",       "valueFrom": "arn:aws:secretsmanager:...:omniquery/web-api-keys" },
        { "name": "PERSIST_DATABASE_URL","valueFrom": "arn:aws:secretsmanager:...:omniquery/persist-db-url" }
      ],
      "healthCheck": {
        "command": ["CMD-SHELL", "python -c \"import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3)\" || exit 1"],
        "interval": 30, "timeout": 5, "retries": 3, "startPeriod": 15
      },
      "logConfiguration": {
        "logDriver": "awslogs",
        "options": {
          "awslogs-group": "/ecs/omniquery",
          "awslogs-region": "us-east-1",
          "awslogs-stream-prefix": "web"
        }
      }
    }
  ]
}
```

```bash
aws ecs register-task-definition --cli-input-json file://taskdef.json --region $AWS_REGION
```

### B.4 Cluster

```bash
aws ecs create-cluster --cluster-name $APP --region $AWS_REGION
```

### B.5 Red y ALB
- **SG-alb**: inbound 443 (y 80→redirect) desde Internet.
- **SG-svc**: inbound 8000 **solo** desde SG-alb. Outbound a 443 (OpenAI) y 5432 (RDS).
- ALB (esquema `internet-facing`) en 2+ subnets públicas.
- **Target group** tipo `ip`, puerto 8000, **health check path `/health`**.
- Listener 443 (cert ACM, §B.8) → forward al target group; listener 80 → redirect a 443.

```bash
# Ejemplo target group (rellena tu VPC)
aws elbv2 create-target-group --name omniquery-tg \
  --protocol HTTP --port 8000 --target-type ip --vpc-id <vpc-id> \
  --health-check-path /health --region $AWS_REGION
```

### B.6 Service ECS

```bash
aws ecs create-service \
  --cluster $APP --service-name omniquery-api \
  --task-definition omniquery \
  --desired-count 2 --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[subnet-a,subnet-b],securityGroups=[sg-svc],assignPublicIp=DISABLED}" \
  --load-balancers "targetGroupArn=<tg-arn>,containerName=omniquery,containerPort=8000" \
  --health-check-grace-period-seconds 30 \
  --region $AWS_REGION
```

Subnets privadas + NAT (o VPC endpoints) para que las tasks lleguen a OpenAI/ECR/Secrets.

### B.7 Autoscaling

```bash
aws application-autoscaling register-scalable-target \
  --service-namespace ecs --resource-id service/$APP/omniquery-api \
  --scalable-dimension ecs:service:DesiredCount --min-capacity 2 --max-capacity 6 \
  --region $AWS_REGION
# Luego una target-tracking policy sobre ECSServiceAverageCPUUtilization (p.ej. 60%).
```

### B.8 TLS + dominio
- `aws acm request-certificate --domain-name api.tudominio.com --validation-method DNS` → valida con Route53.
- Asocia el cert al listener 443 del ALB.
- Route53: registro `A` alias → DNS del ALB.

---

## 6. Multi-pod: cuota y rate limit

El rate limiter de OmniQuery es **por pod** (token bucket en memoria). Con 2+ réplicas:
- Para cuota **global** real, pon WAF rate-based rule en el ALB/App Runner, o un API Gateway/Cloudflare delante.
- `WEB_RATE_LIMIT_PER_MINUTE` sigue siendo defensa por instancia.

---

## 7. Endurecer la DB analizada
- Usa un **rol read-only** en la DB objetivo (defensa en profundidad; el `sql_guard` ya bloquea no-SELECT).
- SG de la DB objetivo: permitir 5432/3306 solo desde el SG del servicio.
- Mantén `COST_EXPLAIN_ENABLED=true` contra warehouses grandes.

---

## 8. Smoke test (post-deploy)

```bash
export API=https://<tu-url-apprunner-o-dominio>
export KEY=prod-key-1

curl $API/health
# {"status":"ok","environment":"production","llm_provider":"openai", ...}

curl -X POST $API/ask \
  -H 'Content-Type: application/json' -H "X-API-Key: $KEY" \
  -d '{"question":"How many customers are there?","connection_url":"postgresql+asyncpg://reader:PWD@host/appdb","max_rows":50}'

# SSE
curl -N -X POST $API/ask/stream -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"question":"top 5 products by revenue","connection_url":"..."}'
```

---

## 9. OpenAPI para consumo por LLM (function calling / GPT Actions)

FastAPI **autogenera** la especificación OpenAPI. Una vez desplegada, está en:

```
GET  $API/openapi.json     # spec OpenAPI 3.1 (JSON)
GET  $API/docs             # Swagger UI
```

### 9.1 Usarla como herramientas de un LLM (OpenAI function calling)
1. Descarga el spec: `curl $API/openapi.json -o omniquery.openapi.json`.
2. Cada operación (`/ask`, `/optimize`, `/schema`) se mapea a una *tool*/función. Puedes:
   - convertir cada `operationId` + `requestBody` schema en un `tools[].function` para la API de OpenAI, o
   - usar un wrapper que traduzca OpenAPI→tools (varios SDKs lo hacen automáticamente).
3. La auth (`X-API-Key`) se inyecta como header fijo en el cliente HTTP del LLM, **no** como parámetro
   que el modelo pueda alucinar.

### 9.2 Como GPT Action / Custom GPT
- En la config del Action, pega la URL `$API/openapi.json` (o el contenido).
- Esquema de auth: **API Key**, header `X-API-Key`.
- Asegura `servers: [{url: https://api.tudominio.com}]` en el spec (FastAPI lo infiere del request;
  si va detrás de proxy, fija `root_path`/`servers` para que las URLs sean absolutas y correctas).
- Restringe `WEB_CORS_ORIGINS` y limita las operaciones expuestas si no quieres dar todo el surface.

### 9.3 Recomendaciones para que el LLM use bien la API
- Da `operationId`, `summary` y `description` claros a cada endpoint (mejora el *tool selection*).
- Documenta `connection_url` / `profile_id` y `max_rows` en los schemas de request.
- Mantén respuestas pequeñas: usa `max_rows` razonable; el LLM consumidor paga tokens por cada fila.

---

## 10. Observabilidad en AWS
- **Logs**: ya van a CloudWatch (`awslogs` driver). El logging de OmniQuery es JSON estructurado con `session_id`.
- **Trazas**: pon `OBS_OTEL_ENABLED=true` y un **sidecar ADOT Collector** exportando a AWS X-Ray;
  apunta `OBS_OTEL_ENDPOINT=http://localhost:4318/v1/traces`. Verás spans `agent.*`, `llm.call`, `usecase.optimize`.
- **Alarmas**: CloudWatch sobre 5xx del ALB, `UnhealthyHostCount`, CPU/Mem de la task, y latencia p95.

---

## 11. Checklist de producción
- [ ] Imagen pinneada por tag (`ECR_URI:0.2.0`), nunca `:latest` en prod.
- [ ] `ENVIRONMENT=production` (obliga `WEB_API_KEYS`).
- [ ] Secretos en Secrets Manager, nunca en env plano ni en el repo.
- [ ] RDS Postgres para persistencia (no SQLite efímero).
- [ ] ≥2 réplicas + gateway/WAF para cuota global.
- [ ] Rol read-only en la DB analizada; SGs mínimos (sin `0.0.0.0/0` a las DBs).
- [ ] TLS por ACM; HTTP→HTTPS redirect.
- [ ] `COST_EXPLAIN_ENABLED=true`.
- [ ] OTEL→X-Ray + alarmas CloudWatch.
- [ ] `servers`/`root_path` correctos para que `/openapi.json` tenga URLs absolutas válidas.

---

## 12. Troubleshooting

| Síntoma | Causa probable | Fix |
|---|---|---|
| `WEB_API_KEYS must be configured` | `ENVIRONMENT=production` sin claves | Inyecta el secreto `web-api-keys`. |
| Task en bucle de reinicio | Health check falla antes de arrancar | Sube `startPeriod`/grace period a 30s. |
| 503 en el ALB | Target unhealthy | Revisa health check path `/health` y SG 8000 desde SG-alb. |
| Timeout llamando OpenAI | Sin salida a Internet | NAT gateway o VPC endpoint; SG outbound 443. |
| `alembic upgrade failed` | RDS inalcanzable / credenciales | Revisa SG 5432 y `PERSIST_DATABASE_URL`. |
| OpenAPI con URLs `http://` o relativas | Detrás de proxy/ALB sin `root_path` | Fija `servers` o `root_path` para URLs absolutas HTTPS. |
| 401 desde el GPT Action | Header de auth mal | API Key en header `X-API-Key`, no como query param. |
