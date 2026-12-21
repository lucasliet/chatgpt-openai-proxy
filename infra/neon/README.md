# Retenção de `proxy_usage` no Neon

Este componente implementa a retenção externa de 30 dias com uma **Neon Function** e um **Function Trigger** agendado para `0 * * * *` em UTC. Ele existe fora do ciclo de vida do FastAPI: o agendamento pode invocar a Function com o proxy parado e com o compute PostgreSQL inicialmente suspenso.

Não é um TTL nativo por linha. A cada execução, o banco calcula o início da hora UTC atual menos 30 dias e exclui `public.proxy_usage` com `hour <= cutoff`. Falhas podem adiar a remoção; uma execução posterior também elimina registros vencidos durante a indisponibilidade.

## Arquivos

- `neon.ts`: declara somente a Function `usagepurge` e seu trigger homônimo. Não altera compute, scale to zero ou outros recursos do projeto.
- `src/index.ts`: seleciona a conexão e registra o pool no runtime do Neon.
- `src/handler.ts`: valida a invocação, registra logs estruturados e só responde após a transação.
- `src/purge.ts`: executa o SQL fixo com timeouts, cutoff pelo relógio do banco e commit explícito.
- `test/`: testes unitários e integração PostgreSQL em banco temporário.

## Pré-requisitos de ativação

1. Confirme que a região do projeto oferece Neon Functions e que sua conta permite gerenciar Functions/triggers. Verifique franquias e custo: um job horário representa aproximadamente 720–744 invocações por mês, além do compute PostgreSQL despertado pelas consultas.
2. Identifique explicitamente projeto, branch, database, schema e role usados pelo proxy. A Function deve apontar para o mesmo database/schema; compartilhar somente a branch não comprova o destino.
3. Inspecione o schema físico antes de habilitar o job:

   ```sql
   SELECT column_name, data_type
   FROM information_schema.columns
   WHERE table_schema = 'public' AND table_name = 'proxy_usage';

   SELECT indexname, indexdef
   FROM pg_indexes
   WHERE schemaname = 'public' AND tablename = 'proxy_usage';
   ```

   O SQL atual exige `hour` como `timestamp with time zone`, com valores UTC e índice utilizável por `hour`. Se houver `timestamp without time zone`, **não ative** antes de confirmar a convenção dos dados legados e adaptar explicitamente o cutoff.
4. Use Node.js 24 ou posterior para desenvolvimento. O runtime implantado é `nodejs24`.

## Verificações

```bash
npm ci
npm run check
npm run format:check
npm test
npm audit
```

Sem `TEST_DATABASE_URL`, apenas o teste de integração PostgreSQL é ignorado. Para executá-lo localmente, aponte a variável para um servidor PostgreSQL **descartável** com permissão de criar bancos:

```bash
TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/postgres npm test
```

O teste cria um banco com nome aleatório, não utiliza tabelas de outros bancos e o remove ao final. Ele valida a fronteira inclusiva, tabela vazia, repetição, execuções concorrentes e sessões em UTC e `America/New_York`. Nenhum teste acessa o Neon ou providers de IA reais.

## Permissão mínima

Por padrão, as variáveis injetadas pelo Neon usam `neondb_owner`. Para aplicar privilégio mínimo, crie uma role de login específica pelo fluxo administrativo do Neon e conceda somente:

```sql
GRANT CONNECT ON DATABASE your_database TO usage_purge;
GRANT USAGE ON SCHEMA public TO usage_purge;
GRANT DELETE ON public.proxy_usage TO usage_purge;
GRANT SELECT (hour) ON public.proxy_usage TO usage_purge;
```

Não conceda acesso a `proxy_user`, API keys, catálogo de preços ou credenciais OAuth. Não configure na Function `ADMIN_API_KEY`, `TOKEN_ENCRYPTION_KEY` nem keys do proxy.

A conexão é escolhida nesta ordem:

1. `USAGE_RETENTION_DATABASE_URL`;
2. `DATABASE_URL_UNPOOLED`, injetada pelo Neon;
3. `DATABASE_URL`.

A transação faz várias chamadas na mesma conexão; por isso a conexão direta é preferida. Para usar a role restrita, forneça sua URL em `USAGE_RETENTION_DATABASE_URL` somente no ambiente de deploy, nunca no repositório. A declaração `onUndefined: "skip"` preserva uma definição anterior quando essa env não estiver presente no shell.

## Revisar e implantar

Use o Neon CLI local do lock. Autentique-se pelo fluxo oficial do CLI e informe o destino explicitamente; não copie connection strings para comandos ou logs.

```bash
npm run plan -- --project-id "$NEON_PROJECT_ID" --branch "$NEON_BRANCH"
```

Revise o plano: ele deve conter apenas `usagepurge` e o trigger horário. Em seguida, com `USAGE_RETENTION_DATABASE_URL` definida no shell caso use a role restrita:

```bash
npm run deploy -- --project-id "$NEON_PROJECT_ID" --branch "$NEON_BRANCH"
```

O deploy é repetível: o slug e o nome do trigger são estáveis, evitando duplicatas. O arquivo não declara `branch`, portanto não reconcilia sizing, suspensão ou outras configurações existentes. O CLI pode gravar variáveis da branch em `.env.local`; esse arquivo está ignorado e não deve ser commitado.

O trigger é criado habilitado. Como `enabled` é omitido em `neon.ts`, desabilitá-lo manualmente não é desfeito pelo próximo deploy. Triggers herdados por branches filhas começam desabilitados; não os habilite em previews.

## Ativação do proxy

1. Publique primeiro o proxy com o padrão `USAGE_RETENTION_MODE=application`.
2. Implante a Function e valide o agendamento em ambiente isolado com dados sintéticos, proxy parado e compute inicialmente suspenso. Confirme também que um cliente externo não consegue forjar `X-Neon-*` no endpoint gerenciado pelo Neon.
3. Habilite o cron horário e comprove uma execução bem-sucedida. A sobreposição temporária com a limpeza do proxy é segura porque ambas removem somente registros já expirados.
4. Somente então configure o FastAPI Cloud:

   ```bash
   fastapi cloud env set USAGE_RETENTION_MODE external
   fastapi deploy
   ```

5. Confirme o deploy e acompanhe pelo menos duas janelas horárias. Verifique a contagem removida e a ausência de buckets vencidos após cada execução.

SQLite sempre usa `application`. PostgreSQL sem esse provisionamento também deve permanecer em `application`; o proxy rejeita `external` somente quando o dialeto efetivo é SQLite, portanto a verificação do agendamento continua sendo responsabilidade do deploy.

## Logs e alertas

```bash
npx neon logs query --source function --service-name neon-function/usagepurge
npx neon triggers list --project-id "$NEON_PROJECT_ID" --branch "$NEON_BRANCH"
```

Os eventos `usage_purge` contêm apenas `status`, `invocation_id`, `scheduled_at`, `cutoff`, `deleted_count`, `duration_ms` e, em falha, a classe do erro. Não registram usuários, tokens, payloads, connection strings ou conteúdo de conversas. Configure alerta quando não houver sucesso por duas janelas horárias; `next_run_at` sozinho não comprova execução.

## Rollback

1. Volte o proxy para `application` e conclua o deploy:

   ```bash
   fastapi cloud env set USAGE_RETENTION_MODE application
   fastapi deploy
   ```

2. Confirme que a limpeza do proxy voltou.
3. Localize o ID com `neon triggers list` e desabilite o trigger externo:

   ```bash
   npx neon triggers disable TRIGGER_ID --project-id "$NEON_PROJECT_ID" --branch "$NEON_BRANCH"
   ```

Uma invocação já enfileirada ainda pode ocorrer. Rollback do mecanismo não restaura dados que já expiraram.
