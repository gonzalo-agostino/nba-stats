<div align="center">

# 🏀 NBA Stats — Props Board & What-If Simulator

**Plataforma de análisis de Player Props NBA, simulación de escenarios dinámicos (lesiones, B2B, rotaciones y WOWY), tracking auditable de rendimiento (Win Rate, ROI y Yield) y evaluación causal de modelos impulsada por LightGBM, SHAP y LangGraph.**

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://python.org)
[![DuckDB](https://img.shields.io/badge/DuckDB-1.1+-FFF000?style=for-the-badge&logo=duckdb&logoColor=black)](https://duckdb.org)
[![LightGBM](https://img.shields.io/badge/LightGBM-4.7+-02569B?style=for-the-badge&logo=scikit-learn&logoColor=white)](https://lightgbm.readthedocs.io)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.165+-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React_19-Vite_Tailwind_PWA-61DAFB?style=for-the-badge&logo=react&logoColor=black)](https://react.dev)

<p align="center">
  <a href="#estado-del-proyecto-y-avances-implementados">Estado y Avances</a> •
  <a href="#cómo-usar-la-app-guía-práctica">Cómo Usar la App</a> •
  <a href="#inicio-rápido-local">Inicio Rápido</a> •
  <a href="#despliegue-y-operación-en-la-nube">Despliegue</a> •
  <a href="#comandos-cli">CLI</a> •
  <a href="#arquitectura">Arquitectura</a> •
  <a href="#licencia-y-propiedad-intelectual">Propiedad</a>
</p>

---

</div>

## ¿Qué hace este proyecto?

**NBA Stats** combina un **tablero visual de Player Props** con un **motor de Machine Learning causal en 2 etapas** (`LightGBM` + `SHAP`), un **simulador What-If / WOWY** (*With Or Without You*) con presupuesto causal de minutos de rotación y un **Copiloto IA con verificador numérico determinístico** para proyectar estadísticas NBA (`MIN`, `PTS`, `REB`, `AST`, `3PM`, `STL`, `BLK`, `TOV`, `PF`, `FGA`, `FTM` y combinadas `RA`, `PR`, `PA`, `PRA`).

El backend opera sobre un **warehouse DuckDB con persistencia durable en Hugging Face Dataset** (manifiesto SHA-256 + CAS + protección anti-truncamiento), captura **historial Point-in-Time append-only** de cuotas, lesiones y predicciones, y ofrece **Paper Trading con integridad temporal prepartido** para medir **Win Rate, ROI, Yield y unidades netas** con auditoría completa.

---

## Estado del Proyecto y Avances Implementados

El desarrollo sigue el plan maestro documentado en [`docs/ROADMAP.md`](docs/ROADMAP.md) (25 implementaciones en 4 fases). A continuación se resume lo completado diferenciando estado de despliegue, integración en `main` y rama de trabajo activa:

### Fase 0 — Estabilización, Confiabilidad y Datos Point-in-Time *(cerrada, integrada en `main` y desplegada en producción)*

- **0.1 Seguridad y autenticación:** autenticación JWT HS256 con contraseñas hasheadas, protección *fail-closed* en producción, token independiente `CRON_API_TOKEN` para tareas programadas, CORS explícito sin comodines, *rate limiting* y sanitización de errores.
- **0.2 Integridad de Paper Trading:** predicciones originales inmutables, auditoría append-only (`grading_audit_log`, migración `001`), fecha NBA en `America/New_York` (EST/EDT) y cálculo centralizado de ROI y Yield.
- **0.3 Confiabilidad del Copiloto IA:** grafo LangGraph con verificador numérico determinístico (`chat_verifier.py` / `verifier.py`), *allowlist* de herramientas, mitigación de *prompt injection*, deadline global y fallback determinístico ante timeouts o fallos del LLM.
- **0.4 Persistencia DuckDB + Hugging Face:** `StorageManager` con jerarquía de locks sin deadlocks, publicación atómica `nba.duckdb` + `nba.duckdb.manifest.json` (SHA-256 y CAS con `parent_commit`), tabla `idempotency_keys` (`002`), preservación estructural anti-truncamiento (`preservation.py`, `F-STORE-007`) y recuperación segura al arrancar.
- **0.5 Caché, rendimiento y consumo de APIs:** *single-flight*, caché TTL con `stale-if-error`, control de presupuesto de créditos de *The Odds API* con *hard-stop*, deduplicación de requests en frontend y contención estadística de combinadas (`STAT-01` / `STAT-02`).
- **0.6 Historial Point-in-Time e integridad temporal (0.6a–0.6d):** migraciones aditivas e idempotentes `003`–`007` (`odds_observations`, `injury_captures`/`injury_observations`, `prediction_runs`/`prediction_snapshots`/`prediction_market_bindings`, `prop_line_provenance` y `paper_trading_exclusions`) con tablas de disponibilidad local (`observed_at <= available_at <= cutoff`) y política prepartido centralizada en servidor (`temporal_integrity.py`).
- **0.7 Testing, CI y Quality Gates:** suite 100% offline (`pytest`), pisos de cobertura, `ruff`, validación TypeScript/Vite PWA, pruebas de contrato navegador API/PWA en Chromium (`DEPLOY-01`) y auditoría de dependencias.

### Fase 1 — Machine Learning Causal, Validación y Versionado

- **1.1 What-If, WOWY y presupuesto de minutos** *(integrada en `main` vía PR #13)*: asignación causal de minutos de rotación en `simulator/rotation.py`, aislamiento de efectos WOWY y paridad entre proyección individual y simulación de equipo.
- **1.2 Eliminación de Data Leakage** *(integrada en `main` vía PR #11)*: separación cronológica de entrenamiento, validación interna, predicciones OOF de minutos y holdout con lectores históricos acotados por *cutoff*.
- **1.3 Feature Builder unificado** *(integrada en `main` vía PR #12)*: contrato `nba-pregame-v1` (`features/unified.py`) compartido entre entrenamiento e inferencia (preservando lectores de modelos legados) y exclusión de simulaciones hipotéticas del historial de predicciones.
- **1.4 Validación temporal y baselines** *(integrada en `main` @ `9231ea8`)*: evaluación walk-forward (5 folds + embargo + holdout congelado) sobre snapshot real con baselines comparativos (incluido Ridge), ablaciones de rotación y bootstrap por jornada.
- **1.5 Versionado de modelos y modo sombra** *(integrada en `main` @ `db16f87`)*: registro versionado (`configs/model_registry.json` + `ml/registry.py`), paquete inmutable del candidato `lgbm-v1-phase14-20261123` publicado y verificado en HF privado, modo sombra reforzado con captura operativa (`POST /api/v1/models/shadow/capture`), calificación emparejada (`GET /api/v1/models/shadow/grade`) y vista experimental **Sombra** en el frontend (`ShadowCompareView.tsx`).

> Para SHAs exactos, resultados de CI, riesgos abiertos (`DEPLOY-02`, scheduler pausado) y próximas fases (`1.6` Distribuciones predictivas, `1.7` Calibración, Fases `2` y `3`), ver [`docs/HANDOFF.md`](docs/HANDOFF.md), [`docs/ROADMAP.md`](docs/ROADMAP.md) y [`docs/AUDIT.md`](docs/AUDIT.md).

---

## Cómo Usar la App (Guía Práctica)

La aplicación web (SPA/PWA en React 19 + Tailwind CSS) cuenta con **autenticación protegida**, **barra superior con buscador** y **5 vistas principales**:

### 1. Pestaña **Props** (Tablero de Player Props y Combinadas)

Es el centro de trabajo diario para analizar líneas reales de jugadores:

1. **Actualizar líneas del día:**
   - Tocá **Actualizar todo** y elegí cómo descargar las líneas de *The Odds API*: **Ahorro** (`PTS + AST + RA + PRA`, hasta 4 créditos/partido), **Completo** (`10 stats`, hasta 10 créditos/partido) o **Solo gratis (sin líneas)** (0 créditos).
   - Los **Spreads y Totales** de cada partido se obtienen **100% gratis** desde ESPN (0 créditos).
   - Cada captura registra procedencia exacta por lado (`OVER` / `UNDER`) y respeta el presupuesto y caché *single-flight*.
2. **Filtros y ordenamiento:**
   - Filtrá por **stat**, **lado** (`OVER / UNDER`), **partido** o **equipo**, y navegá rápidamente con **`↑` / `↓`**.
   - Ordená por **Mayor Convicción**, **Mejor Hit Rate L10** o **Mayor Edge ML** (`Proyección ML - Línea`).
3. **Panel visual de detalle y Constructor de Combinadas:**
   - Gráfico de últimos 20 partidos, splits rápidos (`L5`, `L10`, `L20`, `Local`, `Visitante`), línea alternativa y filtro **Sin jugador (WOWY)**.
   - **Parlay Builder** con validación prepartido en servidor y negociación de contrato API/PWA (`DEPLOY-01`).

### 2. Pestaña **Partidos** (Simulador What-If / Boxscore)

Permite simular el boxscore completo de cualquier partido del calendario o inspeccionar boxscores reales:

- Aplica automáticamente las bajas oficiales (`OUT`) del reporte de **ESPN** y marca equipos en **Back-to-Back (B2B)**.
- **Simulación WOWY y rotaciones en vivo:** tildá o destildá jugadores como **OUT** para redistribuir minutos de rotación, tiros y uso (`USG%`) de forma determinística (costo `$0`).
- Hacé clic en cualquier jugador para ver sus **factores SHAP** o pedir un análisis contextual con IA.

### 3. Pestaña **Rendimiento** (Paper Trading, Win Rate, ROI y Diagnóstico)

Evalúa objetivamente el rendimiento con picks registrados antes del inicio de cada partido:

- Muestra **Win Rate %**, **ROI %**, **Yield %**, **Unidades netas** y conteo de `WIN / LOSS / PUSH / VOID / PENDING`.
- Desglose por **estadística**, **fecha** y **rango de Edge ML**, respaldado por auditoría inmutable (`grading_audit_log`) y registro de exclusiones prepartido.
- Incluye diagnóstico bajo demanda de **uso de APIs, caché y estado de persistencia**.

### 4. Pestaña **Copiloto IA** (Chat LangGraph + Vertex AI)

Permite consultas en lenguaje natural sobre jugadores, partidos, props, combinadas y rendimiento histórico. El agente ejecuta primero las herramientas determinísticas del backend y valida cada cifra con el **Grounding Verifier** antes de responder (con fallback determinístico ante errores o timeouts).

### 5. Pestaña **Sombra** *(experimental — Fase 1.5)*

Compara en paralelo las proyecciones del modelo activo en producción (`legacy-prod-20261126`) contra el candidato causal versionado (`lgbm-v1-phase14-20261123`) sin afectar las predicciones productivas, permitiendo captura prepartido y calificación emparejada por jornada.

---

### 6. Capturador local de Betano para Brave

1. Abrí `brave://extensions`, activá **Modo desarrollador** y elegí **Cargar descomprimida**.
2. Seleccioná la carpeta [`scripts/betano_capture`](scripts/betano_capture) y abrí un partido en Betano Argentina. Si ya estaba abierto, recargá la pestaña una vez.
3. Al aparecer un mercado de jugador compatible, la extensión guarda automáticamente sus selecciones y los cambios de cuota en ese perfil. El menú **Captura Betano** muestra el historial y permite **Exportar JSON**.

La extensión observa los mercados que Betano carga en la pestaña y conserva la línea, el jugador, el lado, el precio decimal, el identificador de selección y la hora de lectura. Los hitos como `20+` quedan identificados como tales. El historial se guarda en el navegador y la integración con el ROI de Sombra está pendiente de vincular cada evento al partido oficial y validar el corte prepartido.

## Flujo Diario Recomendado

Al abrir la app o volver del segundo plano, se muestra la jornada NBA vigente. La fecha cambia a las 04:00 de Nueva York. Podés consultar otras fechas durante el uso de la app.

1. **Actualizar todo** abre un cuadro para elegir **Ahorro** (`PTS + AST + RA + PRA`), **Completo** (`10 stats`) o **Solo gratis (sin líneas)**. En todos los casos sincroniza boxscores y lesiones, califica los picks y combinadas pendientes, y captura **Sombra** para la jornada seleccionada antes del inicio de los partidos.
2. **Revisar lesiones y partidos:** abrí **Partidos** para revisar cruces del día, B2B y bajas confirmadas de ESPN.
3. **Filtrar y validar:** en **Props**, recorré oportunidades con `↑` / `↓`, revisá splits L10/L20, contexto de blowout/defensa rival y simulaciones **WOWY** si hay bajas relevantes.

---

## Inicio Rápido (Local)

### Prerrequisitos
- **Python 3.12+** y [**uv**](https://github.com/astral-sh/uv)
- **Node.js 22+** (o 18+) y **npm**

### 1. Clonar e instalar dependencias

```bash
git clone https://github.com/gonzalo-agostino/nba-stats.git
cd nba-stats

# Backend Python (entorno reproducible bloqueado)
uv sync --locked --python 3.12

# Frontend React
cd frontend
npm ci
cd ..
```

### 2. Configurar variables de entorno

```bash
cp .env.example .env
```

Editá `.env` según tu entorno local (nunca commitees `.env` ni secretos):

```dotenv
# Entorno local y almacenamiento
APP_ENV=development
NBA_STATS_DATA_DIR=data
NBA_STATS_LOG_LEVEL=INFO

# Autenticación local (definí AUTH_PASSWORD o activá bypass solo en development)
AUTH_PASSWORD=tu_password_local
AUTH_TOKEN_SECRET=secreto_aleatorio_largo
# AUTH_BYPASS_LOCAL=true

# The Odds API (requerido para capturar líneas reales en la pestaña Props)
THE_ODDS_API_KEY=tu_api_key_de_the_odds_api

# Vertex AI / Gemini (opcional — solo para el Copiloto IA)
GOOGLE_CLOUD_PROJECT=tu-proyecto-gcp
GOOGLE_CLOUD_LOCATION=us-central1
VERTEX_MODEL_NAME=gemini-3.8-flash

# Persistencia remota (opcional en local)
CORS_ORIGINS=http://localhost:5173
HF_DATASET_REPO=
HF_TOKEN=
```

### 3. Cargar datos y entrenar modelos (solo la primera vez)

```bash
uv run nba-stats ingest
uv run nba-stats build-features
uv run nba-stats train
```

### 4. Levantar la aplicación

**En Windows (1 clic):** hacé doble clic en [`start-nba-stats.bat`](start-nba-stats.bat). Levanta el backend (`:8000`), el frontend (`:5173`), espera el healthcheck y abre el navegador automáticamente.

**Manual (cualquier OS):**

```bash
# Terminal 1 — Backend FastAPI (http://127.0.0.1:8000)
uv run nba-stats serve --reload

# Terminal 2 — Frontend Vite (http://localhost:5173)
cd frontend && npm run dev
```

*(En Windows PowerShell con ExecutionPolicy restringida, usar `npm.cmd` y `npx.cmd`.)*

- Swagger UI: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- Healthcheck: [http://127.0.0.1:8000/api/v1/health](http://127.0.0.1:8000/api/v1/health)

---

## Despliegue y Operación en la Nube

La arquitectura productiva actual corre con:

- **Backend (FastAPI + DuckDB + LightGBM):** contenedor Docker (`Dockerfile`, Python 3.12-slim, usuario no-root) en **Google Cloud Run** (`nba-stats-api`, `us-central1`, escritor único `maxScale=1`).
- **Persistencia durable:** **Hugging Face Dataset privado** (`HF_DATASET_REPO`) sincronizado atómicamente con manifiesto SHA-256 y CAS mediante `StorageManager`.
- **Frontend (React 19 + Vite PWA):** desplegado en **Vercel** con Root Directory `frontend` (`frontend/vercel.json`) y `VITE_API_BASE_URL` apuntando al servicio de Cloud Run.

Los procedimientos completos de despliegue controlado, verificación de snapshots/migraciones, artefactos OCI por digest y recuperación ante incidentes ([ADR-0002](docs/adr/0002-safe-maintenance-forward-fix-recovery.md)) están documentados en [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

---

## Comandos CLI

```bash
# Ingesta incremental de boxscores y rosters desde nba_api
uv run nba-stats ingest

# Ver estado actual del warehouse DuckDB
uv run nba-stats status

# Consultar últimos partidos de un jugador
uv run nba-stats player "Nikola Jokic" --limit 5

# Construir features causales y entrenar modelos LightGBM
uv run nba-stats build-features
uv run nba-stats train

# Simulación What-If desde terminal (costo LLM = $0)
uv run nba-stats simulate "Jamal Murray" --opp LAL --out "Nikola Jokic" --b2b

# Consulta en lenguaje natural al Copiloto LangGraph
uv run nba-stats ask "¿Cómo proyecta Jamal Murray contra LAL en B2B si falta Nikola Jokic?"

# Sincronización diaria y captura de props
uv run nba-stats sync-daily
uv run nba-stats snapshot-props

# Levantar servidor API
uv run nba-stats serve --reload
```

---

## Arquitectura

```mermaid
flowchart TD
    subgraph DataLayer ["1. Fuentes Externas & Persistencia"]
        NBA["nba_api / NBA CDN Boxscores"] --> Ingest["Ingesta Incremental"]
        ESPN["ESPN Injuries & Spreads Gratis"] --> Services["Injury / Slate / Odds Services"]
        Odds["The Odds API Player Props"] --> Services
        Ingest --> DuckDB[("DuckDB Warehouse + Migraciones 001..007")]
        Services --> DuckDB
        DuckDB <--> Storage["StorageManager (CAS + Manifiesto SHA-256)"] <--> HF[("HF Private Dataset")]
    end

    subgraph MLCore ["2. Features Causales, Rotaciones & ML"]
        DuckDB --> Unified["Feature Builder Unificado (nba-pregame-v1)"]
        Unified --> Stage1["Etapa 1: LightGBM MIN"]
        Stage1 --> Rotation["Rotaciones & WOWY Causal"]
        Rotation --> Stage2["Etapa 2: LightGBM Stats + SHAP"]
        Stage2 --> Registry["Model Registry & Modo Sombra"]
    end

    subgraph App ["3. API Protegida, Copiloto IA & PWA"]
        Registry --> WhatIf["What-If Simulator"]
        WhatIf --> Agent["LangGraph + Vertex AI + Verifier"]
        WhatIf & Agent & DuckDB --> API["FastAPI REST (JWT + Rate Limit + Cache)"]
        API --> UI["React 19 + Tailwind PWA (Vercel)"]
    end
```

### Estructura del Proyecto

```text
nba-stats/
├── configs/                  # YAML de ingesta, features, entrenamiento y model_registry.json
├── data/                     # Parquet + DuckDB local (gitignored)
├── artifacts/                # Modelos LightGBM entrenados (gitignored)
├── docs/                     # ROADMAP, HANDOFF, AUDIT, ARCHITECTURE, DEPLOYMENT, reports/ y adr/
├── frontend/                 # SPA/PWA React 19 + TypeScript + Tailwind CSS
│   ├── src/components/       # PropsBoardView, PerformanceView, SlateRadarView, ChatCopilot, ShadowCompareView, etc.
│   ├── src/lib/              # Cliente REST tipado (api.ts), autenticación (auth.ts) y utilidades
│   └── vercel.json           # Configuración de rutas SPA para Vercel
├── scripts/                  # Verificación de migraciones, evaluación Fase 1.4, empaquetado, contrato navegador y release
├── src/nba_stats/
│   ├── api/                  # FastAPI (app, security, cache_control, client_contract, odds, slate, injuries, parlay, paper_trading)
│   ├── data/                 # Ingesta, DuckDB schema, migrations (001..007), storage (CAS), preservation y tablas Point-in-Time
│   ├── features/             # Pipeline SQL, contrato unificado (unified.py) y motor WOWY
│   ├── ml/                   # Entrenamiento causal, evaluación walk-forward, SHAP, registry y modo sombra
│   ├── simulator/            # Motor What-If determinístico y asignación causal de rotaciones
│   ├── agent/                # Copiloto LangGraph + Grounding Verifier determinístico
│   └── cli.py                # CLI Typer
├── tests/                    # Suite offline (unit, integration, security, contract, persistence, ml, e2e)
├── Dockerfile                # Imagen del backend para Cloud Run
├── start-nba-stats.bat       # Launcher local de 1 clic en Windows
└── pyproject.toml
```

---

## Pruebas y Calidad de Código

Las pruebas corren **100% offline** (`APP_ENV=test`, sin acceso a red, Hugging Face ni APIs pagas):

```bash
# Tests unitarios e integración (offline)
APP_ENV=test HF_DATASET_REPO="" HF_TOKEN="" THE_ODDS_API_KEY="" uv run pytest -v

# Linter Python
uv run ruff check src tests

# Verificación TypeScript y build PWA del frontend
cd frontend && npx tsc --noEmit && npm run build
```

---

## Documentación Técnica y Continuidad

La documentación viva de desarrollo, arquitectura, auditoría, despliegues y continuidad se mantiene centralizada en:

- [`AGENTS.md`](AGENTS.md) — Reglas permanentes de persistencia, Definition of Done, seguridad y restricciones.
- [`docs/ROADMAP.md`](docs/ROADMAP.md) — Estado verificado de cada fase y próximos hitos.
- [`docs/HANDOFF.md`](docs/HANDOFF.md) — Estado actual, ramas, SHAs, PRs, CI y bloqueantes.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Arquitectura vigente (persistencia CAS, preservación estructural y datos Point-in-Time).
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — Despliegue controlado, recuperación de artefactos y contingencia.
- [`docs/AUDIT.md`](docs/AUDIT.md) — Hallazgos confirmados, correcciones y riesgos pendientes.
- [`docs/reports/`](docs/reports/) y [`docs/adr/`](docs/adr/) — Informes técnicos por etapa y registros de decisiones arquitectónicas.

---

## Licencia y Propiedad Intelectual

**NBA Stats** es un proyecto de **software propietario**. **Todos los derechos reservados** (*All Rights Reserved*).

El código fuente, la documentación, las configuraciones y los artefactos propios de este repositorio no se distribuyen bajo ninguna licencia de código abierto (*open source*). Queda prohibido copiar, modificar, distribuir, publicar o sublicenciar este software, total o parcialmente, sin autorización previa y expresa del propietario del repositorio.

Lo anterior se aplica **sin perjuicio de las licencias propias de las dependencias, bibliotecas y componentes de terceros** utilizados por el proyecto, los cuales permanecen regidos exclusivamente por sus respectivas licencias originales.
