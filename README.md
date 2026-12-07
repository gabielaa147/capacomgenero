# Gerador de gêneros M3U — Render + Neon

Use apenas listas para as quais você possui autorização. O serviço não transmite vídeos; apenas reclassifica o catálogo e entrega um M3U protegido por token.

## Deploy

1. Envie os arquivos deste diretório à raiz de um repositório privado no GitHub. Nunca envie `.env`, URLs privadas ou bancos locais.
2. Crie um Web Service Python no Render conectado ao repo. Build: `pip install -r requirements.txt`. Start: `uvicorn main:app --host 0.0.0.0 --port $PORT --no-access-log`. Use um único worker/instância. Health check: `/status`.
3. Configure as variáveis de `.env.example` no painel Environment. `IPTV_URL`, `DATABASE_URL`, `PLAYLIST_TOKEN` e `TMDB_API_KEY` (ou `TMDB_READ_TOKEN`) são obrigatórias. Use uma URL de conexão Neon com TLS e um usuário autorizado a criar e escrever tabelas. Gere um token aleatório com `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
4. Abra `/status` para acompanhar. O processamento começa no startup. A playlist fica disponível em `/playlist.m3u?token=SEU_TOKEN` ou `/playlist/SEU_TOKEN.m3u` após a primeira publicação.

## Comportamento

A cada atualização baixa a lista completa em disco, lê uma entrada de cada vez, consulta um espelho SQLite local dos metadados permanentes do Neon, pesquisa novos títulos e grava resultados no Neon individualmente. As nove etapas e o tratamento de tags da versão 4 são mantidos (incluindo o fallback adicional de ano no título). Etapa 7 remove colchetes no nome exibido e tvg-name, preservando episódios. Canais ao vivo, categorias privadas reconhecidas, URLs e capas são preservados. Cada série com a mesma chave normalizada usa o mesmo resultado. IDs explícitos no M3U e IDs da tabela `cover_cache` são reaproveitados, se presentes. A tabela de capas é somente leitura e não é criada/modificada por este projeto. Se não existir, a busca direta continua.

Tabelas próprias: `iptv_genre_matches_v2` (chave, JSON com ID TMDB, título, gêneros, confiança, etapa, origem, similaridade, timestamp); `iptv_genre_maps` (dicionários de gêneros). Resultados positivos não vencem por padrão. Negativos vencem após sete dias. Falhas transitórias não são salvas como negativos. `TRUSTED_ONLY=1` exclui correspondências incertas; padrão aceita etapas 8 e 9. Alterar modo de confiança ou reaproveitamento de capas pode selecionar um conjunto de chaves de cache diferente. A saída em `GENRE_MODE=todos` repete uma entrada em cada gênero; não elimina links alternativos nem garante que o player exiba duplicatas em todos os grupos. `principal` escolhe apenas o primeiro gênero retornado pelo TMDB (não necessariamente um gênero principal oficial). `KEEP_ORIGINAL_CATEGORIES=1` adiciona cópia nas categorias originais. Em caso de erro não fatal de consulta, a entrada sem classificação fica na categoria original; em erro fatal (origem inválida, autenticação, banco indisponível etc.), o arquivo anterior não é substituído enquanto existir no disco. Status inclui `stats.erro`. O banco preserva os resultados mesmo quando o processo é interrompido.

`UPDATE_SECONDS=86400` agenda a próxima atualização 24 horas após uma atualização bem-sucedida. Falhas fatais são repetidas depois de `RETRY_SECONDS=900`. Não é um cron em horário fixo. O plano gratuito do Render pode hibernar após 15 minutos e perder arquivos locais; o Neon preserva os gêneros, mas o M3U precisa ser reconstruído no próximo startup. Para preservar também o arquivo e manter o agendamento, use serviço sempre ativo e disco persistente, com `DATA_DIR` apontando para o mount. O projeto não armazena links de reprodução no Neon. O plano gratuito tem franquias compartilhadas de horas e tráfego; acompanhe os limites.

## Importar cache local existente (opcional)

No PC, instale `pip install -r requirements.txt`, copie o `.env` para a pasta do projeto (ou configure `DATABASE_URL` no terminal) e execute:

```
python importar_cache.py "C:\caminho\generos_cache.db"
```

Importa as tabelas da versão 2/3/4 sem alterar o arquivo local ou apagar os resultados existentes do Neon. Prevalece o registro mais recente. Mantenha as mesmas opções de `--neon` e confiança que usava no CLI para reaproveitar as chaves. Faça a importação antes do primeiro deploy, preferencialmente.

## Diagnóstico

`/status` ou `/` retorna `ready`, `updating`, `phase`, `updated_at`, `last_attempt`, `next_update_at` (Unix segundos), `published_entries`, `tmdb_requests`, `cover_ids_loaded`, `error`, e `stats` (entrada, classificados, cache, consultados, sem_genero, erro, saida, etc.; contadores ausentes significam zero). As estatísticas são atualizadas a cada 100 entradas ou ao finalizar. `published_entries` pode ser nulo após restart com arquivo persistente até a próxima publicação. Não registra a URL privada nem os tokens nos logs; use `--no-access-log`.

## Testes

`python -m unittest -v test_service` executa testes com TMDB e armazenamento simulados. Não substitui teste de integração com Neon real e Render.
