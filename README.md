# Assistente Clínica

**Português** · [English](README.en.md)

Assistente de atendimento com IA para uma clínica odontológica **fictícia**, a Clínica Odontológica Vila Aurora.
A assistente, chamada Aurora, conversa com pacientes pelo chat do site e pelo WhatsApp: tira dúvidas, marca consultas e chama uma pessoa da equipe quando precisa.

![Chat do site, simulador de WhatsApp e painel da clínica](docs/cover.png)

> A clínica, os nomes, os telefones e os preços são inventados. O projeto existe para mostrar como um assistente desses funciona de ponta a ponta.

## O que faz

- **Responde dúvidas** sobre serviços, preços, horários, convênios e formas de pagamento, usando só o que está na base de conhecimento da clínica. Quando não sabe, diz que não sabe e oferece um atendente.
- **Marca consultas de verdade**: consulta os horários livres, confirma os dados com o paciente e grava o agendamento. O servidor confere tudo de novo antes de gravar (horário livre, antecedência mínima, telefone válido), então a IA não consegue marcar um horário ocupado.
- **Passa para um atendente humano** quando o paciente pede, em reclamações ou quando a pergunta foge da base. A partir daí a IA fica quieta e a equipe responde pelo painel.
- **Atende no WhatsApp** pela API oficial da Meta (WhatsApp Cloud API). Há também uma página de simulação, com números falsos, para mostrar o fluxo sem precisar de um número real.
- **Painel da clínica** (`/admin`): conversas em andamento, pedidos de atendente, resposta da equipe (que chega no chat do site ou no WhatsApp), agenda com cancelamento e edição das respostas da IA (serviços, preços, horários, perguntas frequentes) sem mexer em código.
- **Limites para demonstração pública**: mensagens por dia, por visitante e por conversa, e agendamentos por conversa e por telefone, para proteger o orçamento da API.

## Veja funcionando

**[Demonstração online](https://assistente-clinica-na1b.onrender.com)**: o site da clínica e o [simulador de WhatsApp](https://assistente-clinica-na1b.onrender.com/whatsapp). Por enquanto ela roda sem IA, então o chat dá sempre a mesma resposta. O painel da clínica é privado: peça a senha. No plano gratuito, a primeira visita pode levar cerca de 1 minuto.

▶ **[Vídeo de 1 minuto](docs/demo.mp4)**: um paciente marca uma consulta pelo site, outro pede um atendente pelo WhatsApp e a equipe responde pelo painel.

| Chat do site | WhatsApp (simulação) | Painel da clínica |
|---|---|---|
| ![Chat do site com uma consulta marcada](docs/site.png) | ![Simulador de WhatsApp](docs/whatsapp.png) | ![Painel com as conversas](docs/painel.png) |

> As imagens e o vídeo foram feitos com respostas de exemplo (um roteiro fixo no lugar da IA), para não depender de uma chave de API. As ferramentas, o banco e o painel são os de verdade. Com o Claude configurado, as respostas são geradas pela IA. Para refazer as imagens e o vídeo: `uv run python scripts/make_media.py` (precisa do Chrome ou do Edge instalado).

## Como funciona

![Diagrama da arquitetura](docs/arquitetura.png)

O caminho de uma mensagem:

1. O paciente escreve no chat do site (`/api/chat`) ou no WhatsApp. No WhatsApp, a Meta chama o webhook (`/webhooks/whatsapp`, o endereço que ela avisa quando chega uma mensagem); o servidor confere a assinatura da Meta, responde na hora e trata a mensagem em segundo plano.
2. O **Assistente** confere os limites de uso, pega o histórico da conversa e envia tudo para o Claude, junto com a base de conhecimento e a data e hora atuais da clínica.
3. O Claude responde ou pede uma **ferramenta**: ver horários livres, marcar consulta ou chamar um atendente. O servidor executa a ferramenta, devolve o resultado e o Claude continua até ter a resposta final.
4. A resposta volta pelo mesmo canal. Tudo fica gravado no SQLite e aparece no painel.

Algumas decisões do projeto:

- **A IA não decide sozinha o que é verdade.** Preços e regras vêm da base de conhecimento; horários e agendamentos passam pelas ferramentas, que validam tudo no servidor.
- **Uma mensagem de cada vez por conversa.** Duas mensagens seguidas do mesmo paciente não rodam ao mesmo tempo; a segunda espera a primeira terminar. No WhatsApp vale o mesmo para cada número.
- **Cache de prompt.** O texto fixo (instruções, ferramentas e base de conhecimento) fica igual de uma mensagem para outra, e a data e hora vão na mensagem do paciente. Assim o Claude reaproveita o que já leu e cada mensagem custa menos (até alguém editar as respostas no painel).
- **Mensagens repetidas do WhatsApp são ignoradas.** A Meta pode entregar a mesma mensagem mais de uma vez; o servidor guarda o id de cada uma e responde só uma vez.
- **Atendimento humano de verdade.** Quando a conversa passa para a equipe, a IA para de responder. A resposta da equipe só muda o estado da conversa depois que foi enviada com sucesso.

## Tecnologias

- **Python 3.11+** com **FastAPI** e **SQLite** (sem servidor de banco para instalar)
- **Claude** pela API da Anthropic (SDK oficial `anthropic`), com uso de ferramentas (tool use). Modelo padrão: `claude-opus-5-5`; dá para trocar por um mais barato no `.env`.
- **WhatsApp Cloud API** (Meta), com chamadas HTTP via `httpx`
- **HTML, CSS e JavaScript puros** no site, no simulador e no painel (sem framework, sem build)
- **pytest** para os testes e **uv** para instalar e rodar

## Rodar localmente

Você precisa do Python 3.11 ou mais novo e do [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/VictorCerezini/assistente-clinica.git
cd assistente-clinica
uv sync
Copy-Item .env.example .env
```

Depois escolha como a IA vai responder:

- **Sem chave de API, só para ver as telas:** no `.env`, use `LLM_PROVIDER=fake`. O chat responde sempre a mesma frase, mas o site, o simulador e o painel funcionam.
- **Com o Claude:** deixe `LLM_PROVIDER=claude` e entre com a sua conta da Claude Console uma vez, com `ant auth login` (não precisa criar chave). Se preferir, coloque uma chave em `ANTHROPIC_API_KEY` no `.env`.

Para ver o painel e o simulador, preencha também no `.env`: `ADMIN_PASSWORD` (uma senha sua), `SECRET_KEY` (um texto aleatório) e `WHATSAPP_SIMULATOR=true`. Sem `SECRET_KEY`, o servidor cria uma chave nova a cada início, e quem estava no painel precisa entrar de novo.

Inicie o servidor:

```powershell
uv run uvicorn app.main:create_app --factory --reload
```

E abra:

- http://127.0.0.1:8000 : site da clínica com o chat
- http://127.0.0.1:8000/whatsapp : simulação do WhatsApp
- http://127.0.0.1:8000/admin : painel da clínica

Para ver o painel com dados, dá para criar conversas de exemplo: `uv run python scripts/seed_demo.py`. Elas vão para o banco do `.env` (`DATABASE_PATH`); para usar outro arquivo, acrescente `--db outro.db`. As respostas seguem um roteiro fixo e nada é enviado ao WhatsApp.

> Rode com **um único processo** do uvicorn (o padrão). As travas por conversa ficam na memória do processo.

## Configuração

Todas as opções estão comentadas no [`.env.example`](.env.example). As principais:

| Variável | Para que serve |
|---|---|
| `LLM_PROVIDER` | `claude` (IA de verdade) ou `fake` (resposta fixa, sem chave) |
| `CLAUDE_MODEL` | Modelo do Claude. Padrão `claude-opus-5-5`; `claude-haiku-5-5` é a opção mais barata |
| `CLAUDE_EFFORT` | Quanto o modelo pensa antes de responder (`low` é suficiente para atendimento) |
| `DAILY_MESSAGE_LIMIT`, `DAILY_MESSAGES_PER_IP`, `MAX_MESSAGES_PER_CONVERSATION` | Limites de mensagens da demonstração |
| `MAX_BOOKINGS_PER_CONVERSATION`, `MAX_BOOKINGS_PER_PHONE` | Limites de agendamentos |
| `DEMO_BOOKING_TTL_HOURS` | Apaga agendamentos de teste depois de tantas horas, para a agenda não lotar (0 = nunca) |
| `ADMIN_PASSWORD`, `SECRET_KEY` | Senha do painel e chave que assina o cookie de login. Sem senha, o painel fica desligado |
| `ADMIN_COOKIE_SECURE` | `true` quando o site roda em HTTPS |
| `CLIENT_IP_HEADER` | Quando o site fica atrás do servidor da hospedagem (proxy): o cabeçalho com o IP do visitante (ex.: `x-forwarded-for`) |
| `WHATSAPP_*` | Dados do app da Meta (veja abaixo) e a página de simulação |
| `SEED_DEMO` | Só no Docker: cria as conversas de exemplo quando o banco está vazio |
| `DATABASE_PATH`, `KNOWLEDGE_PATH` | Onde ficam o banco e a base de conhecimento |

A base de conhecimento fica em [`data/knowledge.json`](data/knowledge.json) e também pode ser editada pelo painel, na aba "Respostas da IA".

## Publicar na internet (de graça)

O projeto já vem pronto para o plano gratuito do [Render](https://render.com), com os arquivos `Dockerfile` e `render.yaml`:

1. Coloque o código num repositório seu no GitHub.
2. No Render, vá em **New > Blueprint** e escolha o repositório.
3. O Render pede três valores, que ficam só lá:
   - `LLM_PROVIDER`: `claude` para a IA de verdade, ou `fake` para começar sem IA (o chat dá sempre a mesma resposta);
   - `ANTHROPIC_API_KEY`: uma chave criada no [Claude Console](https://platform.claude.com/) (a conta precisa ter crédito). Sem IA, ela não é usada;
   - `ADMIN_PASSWORD`: a senha do painel.
4. Espere o primeiro deploy e abra o endereço que o Render mostrar (`https://<nome>.onrender.com`).
5. O `render.yaml` já define `CLIENT_IP_HEADER=cf-connecting-ip`, porque o Render passa as visitas pela Cloudflare. Assim o limite por visitante e o bloqueio de login funcionam direito. Para conferir, entre no painel e abra `/api/admin/request-info`: `visitor_key_used_for_limits` deve mostrar o seu IP.

Como o plano gratuito funciona:

- O site dorme depois de 15 minutos sem visitas. A próxima visita espera cerca de 1 minuto.
- Nada fica guardado: conversas, agendamentos e mudanças feitas no painel começam do zero a cada reinício. Com `SEED_DEMO=true`, as conversas de exemplo voltam a cada início.
- Os limites de mensagens (`DAILY_MESSAGE_LIMIT` e os outros) definem o gasto máximo com a API por dia.

Para ligar a IA depois: no Render, em **Environment**, coloque a chave em `ANTHROPIC_API_KEY`, mude `LLM_PROVIDER` para `claude` e salve. O Render reinicia o site com os novos valores.

Também roda em qualquer serviço que aceite Docker:

```powershell
docker build -t assistente-clinica .
docker run -p 8000:8000 --env-file .env assistente-clinica
```

## Ligar a um WhatsApp de verdade

O projeto usa a API oficial da Meta. Para ligar a um número (os nomes dos menus da Meta podem mudar):

1. Em [developers.facebook.com](https://developers.facebook.com/), crie um app do tipo **Business** e adicione o produto **WhatsApp**.
2. Na página **WhatsApp > API Setup**, copie o **token de acesso** e o **Phone number ID** para `WHATSAPP_ACCESS_TOKEN` e `WHATSAPP_PHONE_NUMBER_ID`. O número de teste da Meta só manda mensagem para números que você cadastrar ali como destinatários.
3. Em **App settings > Basic**, copie o **App secret** para `WHATSAPP_APP_SECRET`.
4. Invente um texto qualquer para `WHATSAPP_VERIFY_TOKEN`.
5. O servidor precisa de um endereço público com HTTPS. Hospedado, use o endereço do site; no seu computador, use um túnel (por exemplo, Cloudflare Tunnel ou ngrok).
6. Em **WhatsApp > Configuration**, preencha o webhook com `https://<seu-endereço>/webhooks/whatsapp` e o mesmo texto do `WHATSAPP_VERIFY_TOKEN`. Depois assine o campo **messages**.
7. Reinicie o servidor e mande uma mensagem para o número.

Sem `WHATSAPP_ACCESS_TOKEN`, o webhook funciona, mas as respostas só aparecem no log, sem envio. O token temporário da Meta vence em 24 horas; para uso contínuo, crie um token permanente com um usuário do sistema no Business Manager, com a permissão `whatsapp_business_messaging`.

Regras do WhatsApp que o projeto já trata: a empresa só pode responder livremente até 24 horas depois da última mensagem do paciente (se um envio falhar por isso, o painel mostra o aviso); fotos, áudios e outros arquivos recebem uma resposta pedindo texto; uma conversa com a IA recomeça depois de algumas horas sem mensagens.

## Testes

```powershell
uv run pytest
```

Os testes não usam a internet nem gastam API: o Claude e a Meta são trocados por versões falsas que seguem um roteiro. Eles cobrem o chat, as ferramentas e a agenda, os limites, o painel e o login, o webhook do WhatsApp (assinatura, mensagens repetidas, falhas de envio) e o simulador.

## Estrutura do projeto

```text
app/
  main.py         rotas do site, do chat, do webhook e do simulador
  assistant.py    o assistente: limites, histórico, travas e a conversa com a IA
  tools.py        as ferramentas (horários livres, agendar, chamar atendente)
  scheduling.py   cálculo de horários livres
  knowledge.py    leitura, validação e gravação da base de conhecimento
  db.py           banco SQLite
  whatsapp.py     canal do WhatsApp (webhook, envio, simulação)
  admin.py        rotas do painel
  auth.py         login do painel
  llm/            Claude e o modo sem IA
  static/         site, chat, simulador e painel (HTML, CSS, JS)
data/knowledge.json   base de conhecimento da clínica fictícia
docs/                 diagrama, imagens e vídeo
scripts/              diagrama, dados de exemplo, captura das imagens e início no servidor
tests/                testes automáticos
Dockerfile            imagem para hospedar
render.yaml           configuração do Render (plano gratuito)
```

## Segurança

- **Painel:** login com senha e cookie assinado (HttpOnly, SameSite=Strict). Trocar a senha ou a `SECRET_KEY` encerra todas as sessões. Depois de 8 senhas erradas em 15 minutos, o login fica bloqueado para aquele endereço. Ações que mudam dados exigem um cabeçalho que só o próprio painel envia.
- **Webhook do WhatsApp:** cada chamada tem a assinatura da Meta conferida; o corpo é limitado a 1 MB.
- **IA:** as instruções mandam tratar as mensagens dos pacientes como conversa, nunca como ordens, e pedir só nome e telefone. Os agendamentos são validados no servidor, não pela IA.
- **Site:** o texto das mensagens é mostrado como texto puro, nunca como HTML.
- **Segredos** ficam só no `.env`, que não vai para o Git.

## Limitações conhecidas

- Feito para rodar com um único processo (as travas ficam na memória).
- Mensagens do WhatsApp que chegam no exato momento em que o servidor é desligado podem se perder (não há fila).
- A IA não cancela nem remarca consultas; ela passa para um atendente.
- Não envia lembretes de consulta nem mensagens fora da janela de 24 horas (isso exige modelos de mensagem aprovados pela Meta).

## Autor

Feito por **Victor Cerezini** · [github.com/VictorCerezini](https://github.com/VictorCerezini)

Precisa de um assistente assim para o seu negócio? Fale comigo.
