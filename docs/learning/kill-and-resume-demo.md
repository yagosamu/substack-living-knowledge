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

### Tentativa descartada: kill depois do fim dos runs

Em 2026-12-12, registrei `https://www.decodingai.com/feed` no stack real. A primeira inscrição usou o evento `01M9NF35JHJP3WRMQ9C6GF85E1` e o run de descoberta `01M9NF35T7JJGW3ZJHXX7TJWJM`, que terminou com `considered=5, emitted=5`.

Eu matei a API às `15:49:20Z`, mas o último run de ingestão já havia terminado às `15:49:16.919Z`. A API voltou com 5 artigos e 62 passagens, sem runs para retomar. Essa tentativa, portanto, não serviu como evidência de durabilidade. Como o banco estava vazio antes da demonstração, removi somente os dados criados por ela e repeti o exercício com o kill disparado pelo primeiro retorno de embedding.

### Execução válida: interrupção durante a ingestão

A segunda inscrição usou:

- evento `01M9NF530EGY08SSVNE6ZQ81RT`;
- run `add-publication` `01M9NF531TDAM94B5VEFA7422W`, concluído às `15:50:12.272Z` com `considered=5, emitted=5`.

O kill ocorreu às `15:50:14Z`, logo depois do retorno `200 OK` do primeiro `embed` do run `01M9NF550JTTH4WSZAP47BCRR7`. Nesse momento havia zero artigos, zero passagens e zero custos persistidos. `GET /health` deixou de aceitar conexão, enquanto Postgres e Adminer continuaram ativos e `http://localhost:8288/health` respondeu `{"status":200,"message":"OK"}`. Ou seja, somente o processo da API foi derrubado.

Reiniciei a API às `15:50:28Z`, sem apagar o banco nem o estado do Inngest. Os quatro runs que já tinham buscado seus artigos voltaram com os mesmos IDs e não executaram `fetch-article` novamente. O quinto run ainda não tinha começado antes do kill e executou normalmente depois da volta:

| Run `ingest-article` | Antes do kill | Depois da reinicialização | Comparação com a previsão |
| --- | --- | --- | --- |
| `01M9NF550JTTH4WSZAP47BCRR7` | 1 fetch, 1 embed, não concluído | **0 fetch**, 1 embed, concluído às `15:50:47.727Z` | Manteve o ID e retomou em `embed`. O embed foi repetido porque o kill ocorreu depois da resposta do provedor e antes do journal, exatamente a exceção *at-least-once* prevista. |
| `01M9NF550KCGP55AB1WMHYK2DV` | 1 fetch, 0 embed, não concluído | **0 fetch**, 1 embed, concluído às `15:50:39.588Z` | Manteve o ID e retomou em `embed`, sem repetir os passos anteriores. |
| `01M9NF550M71M6YYQD861321AW` | 1 fetch, 0 embed, não concluído | **0 fetch**, 1 embed, concluído às `15:50:40.824Z` | Manteve o ID e retomou em `embed`, sem repetir os passos anteriores. |
| `01M9NF550MVMHWSAB1WVYN0G9Y` | 1 fetch, 0 embed, não concluído | **0 fetch**, 1 embed, concluído às `15:50:36.882Z` | Manteve o ID e retomou em `embed`, sem repetir os passos anteriores. |
| `01M9NF550M085GWWS9XRJ7TMBP` | Ainda não havia começado | 1 fetch, 1 embed, concluído às `15:50:35.012Z` | Como previsto para um run aguardando capacidade, começou depois da volta sem uma nova inscrição. |

O run `add-publication` da segunda inscrição terminou antes do kill e não foi executado novamente, como previsto. Os quatro runs em andamento repetiram a função do início, visível pelas várias linhas `ingest-article started`, mas os resultados de `check-allowlist`, `fetch-article` e `chunk` vieram do journal: nenhum deles fez outro GET do artigo depois da reinicialização.

Trechos do run interrompido, antes do kill:

```json
{"timestamp":"2026-12-12T15:50:12.695Z","message":"HTTP Request: GET https://www.decodingai.com/p/inngest-vs-langchain-coding-agents-benchmark \"HTTP/1.1 200 OK\"","run_id":"01M9NF550JTTH4WSZAP47BCRR7","step":"fetch-article"}
{"timestamp":"2026-12-12T15:50:14.811Z","message":"HTTP Request: POST https://api.openai.com/v1/embeddings \"HTTP/1.1 200 OK\"","run_id":"01M9NF550JTTH4WSZAP47BCRR7","step":"embed"}
```

Depois da reinicialização, o mesmo ID apareceu diretamente em `embed`, sem outro `fetch-article`, e terminou:

```json
{"timestamp":"2026-12-12T15:50:46.347Z","message":"ingest-article started","run_id":"01M9NF550JTTH4WSZAP47BCRR7","function":"ingest-article"}
{"timestamp":"2026-12-12T15:50:46.912Z","message":"HTTP Request: POST https://api.openai.com/v1/embeddings \"HTTP/1.1 200 OK\"","run_id":"01M9NF550JTTH4WSZAP47BCRR7","step":"embed"}
{"timestamp":"2026-12-12T15:50:47.727Z","message":"ingest-article completed","article_id":5,"passage_count":19,"run_id":"01M9NF550JTTH4WSZAP47BCRR7","function":"ingest-article"}
```

Na UI do Inngest Dev Server v1.53.0 (`http://localhost:8288/runs`), o mesmo run aparece como `Completed`, com duração de 35,492 s. O trace contém uma entrada para `check-allowlist`, `fetch-article`, `chunk`, `embed`, `persist` e `emit`; `embed` atravessa a janela da interrupção com 34,038 s. Isso confirma visualmente a continuação do mesmo run e concorda com os logs de que os passos anteriores não foram refeitos.

### Novo registro depois da conclusão

Depois que os cinco artigos estavam armazenados, registrei o mesmo feed novamente:

- evento `01M9NF74K94VBA51XKTE48BXTT`;
- run `add-publication` `01M9NF74Q1VKVB67VKXAV41H1P`.

O resultado foi exatamente o previsto:

```json
{"timestamp":"2026-12-12T15:51:19.627Z","message":"add-publication completed","event_id":"01M9NF74K94VBA51XKTE48BXTT","result":{"considered":5,"emitted":0},"run_id":"01M9NF74Q1VKVB67VKXAV41H1P","function":"add-publication"}
```

Não houve novos runs `ingest-article` nem novas chamadas à OpenAI. As contagens permaneceram em 5 artigos e 62 passagens. A execução válida persistiu 5 linhas de custo, total estimado de US$ 0,000262; o embed repetido pela janela anterior ao journal não criou uma segunda linha de custo.

### Saúde e duplicidade

`GET http://localhost:8000/health` respondeu:

```json
{"status":"ok","database":"ok","inngest":"ok","articles":5,"passages":62}
```

Executei no Adminer, conectado ao banco `living_kb`:

```sql
SELECT
  (SELECT count(*) FROM articles) AS articles,
  (SELECT count(*) FROM passages) AS passages,
  (SELECT count(*) FROM (
    SELECT canonical_id FROM articles GROUP BY canonical_id HAVING count(*) > 1
  ) a) AS duplicate_articles,
  (SELECT count(*) FROM (
    SELECT article_id, chunk_index FROM passages
    GROUP BY article_id, chunk_index HAVING count(*) > 1
  ) p) AS duplicate_passages;
```

Resultado exibido pelo Adminer:

| articles | passages | duplicate_articles | duplicate_passages |
| ---: | ---: | ---: | ---: |
| 5 | 62 | 0 | 0 |

As previsões principais foram confirmadas: retomada com os mesmos run IDs, replay sem repetir fetch, início de run pendente sem novo evento, descoberta idempotente no novo registro e ausência de duplicidades. A repetição do único embed cuja resposta chegou antes do kill não contradiz a previsão: seu resultado ainda não tinha sido registrado no journal.
