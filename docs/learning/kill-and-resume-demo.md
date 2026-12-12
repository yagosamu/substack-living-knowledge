# Demo de interrupção e retomada durável

## Previsões (escritas antes da execução)

Data: 2026-12-12T13:57:05Z. Branch: `task/13-kill-and-resume-demo`, commit inicial `986e4df`.

Vou registrar a Decoding AI Magazine pelo feed real `https://www.decodingai.com/feed`, aguardar haver ingestões em execução e matar o processo da API sem derrubar Postgres nem Inngest. Depois vou reiniciar a mesma API, sem apagar o banco nem o estado do orchestrator, e acompanhar os mesmos runs até o fim.

| Runs | Previsão |
| --- | --- |
| `add-publication` da primeira inscrição | Deve terminar antes da interrupção, pois vou esperar o fan-out. Não deve ser executado novamente quando a API voltar. |
| Runs `ingest-article` já concluídos antes da interrupção | Devem permanecer concluídos, com os mesmos run IDs, sem novas tentativas. |
| Runs `ingest-article` em execução durante a interrupção | O processo morre no passo atual. Na volta, cada run deve manter o mesmo run ID e repetir a função do início, mas os passos concluídos devem vir do journal. O primeiro passo não concluído é executado de novo; em particular, um `embed` já registrado não deve gerar outra cobrança. |
| Runs `ingest-article` aguardando o limite de concorrência | Devem continuar pendentes e começar somente quando houver capacidade, sem depender de uma nova inscrição. |

Como cada passo é *at-least-once*, uma interrupção depois do efeito lateral e antes do journal pode repetir esse passo. Isso não contradiz a previsão de não repetir passos cuja conclusão já foi registrada. Upserts e a transação de `persist` devem impedir linhas parciais ou duplicadas.

Na segunda inscrição, prevejo um novo run de descoberta. Se todas as ingestões tiverem concluído, `select-new` deve encontrar zero artigos novos e `emit-discovered` deve retornar `0`. Se algum artigo tiver falhado definitivamente, somente os artigos ainda ausentes de `articles` devem ser anunciados.

Ao final, `GET /health` deve estar `ok`; a contagem de artigos e passagens deve permanecer igual antes e depois da segunda inscrição. A consulta usada para conferir no Adminer deve encontrar zero IDs canônicos duplicados e zero pares `(article_id, chunk_index)` duplicados.

## Observações

A execução ainda não começou quando estas previsões foram escritas.
