# Deploy de demonstração na AWS (EC2)

Deploy público do Observa SP em http://54.234.175.195, no ar desde 02/12/2026 às 17:13
(horário de São Paulo). Os arquivos usados estão em [deploy/aws](../deploy/aws).

## O que roda no servidor

| Serviço (systemd) | O que faz | Arquivo |
|---|---|---|
| `observa-coletor` | Coleta real da SPTrans a cada 30 s com o worker resiliente da US29 (retentativas, lacunas) | [observa-coletor.service](../deploy/aws/observa-coletor.service), [coletor_servidor.py](../deploy/aws/coletor_servidor.py) |
| `observa-api` | API Flask em gunicorn, só em `127.0.0.1:5000` | [observa-api.service](../deploy/aws/observa-api.service), [wsgi.py](../deploy/aws/wsgi.py) |
| `observa-sondagem` | Monitor de disponibilidade da API e do site, uma rodada por minuto (US30) | [observa-sondagem.service](../deploy/aws/observa-sondagem.service) |
| `nginx` | Site estático em `/` e API em `/backend/`; substitui o `X-Forwarded-For` pelo IP real (US11-T02) | [observa.nginx](../deploy/aws/observa.nginx) |

Todos têm `Restart=always` e estão habilitados: voltam sozinhos se o processo cair ou a máquina
reiniciar.

## Limites desta máquina (e por que o deploy é de demonstração)

A instância tem 1 GB de RAM e cerca de 2 GB livres em disco. Um dia de coleta ocupa perto de
1,2 GB mesmo em Parquet, então:

- o banco é **SQLite local**, não o MySQL da equipe (Aiven);
- [coletor_servidor.py](../deploy/aws/coletor_servidor.py) **apaga posições com mais de 15 minutos**
  (`OBSERVA_RETER_MINUTOS`). Os registros de cada ciclo (`execucoes_coleta`) ficam todos, por isso a
  Qualidade da coleta e a Saúde mostram o dia inteiro;
- a cadeia de viagens e indicadores (`app.tarefas`) **não roda aqui**: o Histórico por linha e o Mapa
  de indicadores aparecem vazios no deploy. Ela roda com o MySQL da equipe e foi demonstrada com
  dados reais nos vídeos da apresentação.

Para operação completa: apontar `DATABASE_URL` para o MySQL do Aiven (com `MYSQL_SSL_CA`), remover a
poda, aumentar o disco e rodar `python -m app.tarefas` como mais um serviço.

O lock singleton do coletor (`GET_LOCK`) é exclusivo do MySQL; com SQLite, `coletor_servidor.py` usa
um lock local, e o systemd garante que só exista um processo coletor.

## Como instalar do zero (Ubuntu 22.04)

1. Empacotar o código no computador local, a partir da raiz de cada repositório:

   ```bash
   # backend
   tar --exclude='__pycache__' -czf backend.tgz app app.py data docs migrations scripts requirements.txt
   # frontend
   tar --exclude='__pycache__' -czf frontend.tgz *.html css js data assets
   ```

2. Copiar para o servidor os dois pacotes, os arquivos de `deploy/aws` e o `.env` preenchido a partir
   de [observa.env.example](../deploy/aws/observa.env.example) (salvo como `observa.env`):

   ```bash
   scp backend.tgz frontend.tgz deploy/aws/* observa.env ubuntu@SERVIDOR:/tmp/
   ```

3. No servidor: `bash /tmp/instalar.sh` e depois `rm /tmp/observa.env`. O script instala Python e o
   ambiente virtual, cria 1 GB de swap, instala os serviços e o site do nginx, e aponta o frontend
   para a API em `/backend/`. Por fim, `sudo cp /tmp/observa-sondagem.service /etc/systemd/system/ &&
   sudo systemctl daemon-reload && sudo systemctl enable --now observa-sondagem`.

## Operação

- Estado: `systemctl status observa-coletor observa-api observa-sondagem nginx`
- Logs da coleta: `sudo journalctl -u observa-coletor -f` (uma linha `Ciclo ...: OK` a cada 30 s)
- Reiniciar a coleta: `sudo systemctl restart observa-coletor`
- Conferir de fora: `curl "http://SERVIDOR/backend/posicoes/atuais?modo=ultima_coleta"`

O token da SPTrans fica só em `/srv/observa/backend/.env`, com permissão 600, fora do repositório.
