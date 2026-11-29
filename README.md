# sqlit-provider-querypie

QueryPie (MySQL and PostgreSQL) connections for
[sqlit](https://github.com/Maxteabag/sqlit).

## Install

Install next to sqlit (1.6.4–1.7.x):

```sh
pip install sqlit-provider-querypie
```

## Usage

```sh
sqlit connections add querypie_postgresql --name example \
  --server querypie.example.com --querypie-connection example-main
sqlit query -c example -q 'SELECT 1'
```

Use `querypie_mysql` for MySQL. A login window opens on the first connect.

## Stored configuration

`~/.config/sqlit/connections.json`:

```json
{
  "name": "example",
  "db_type": "querypie_postgresql",
  "options": {
    "querypie_connection": "example-main",
    "querypie_timeout": "120"
  },
  "endpoint": {
    "kind": "tcp",
    "host": "querypie.example.com",
    "port": "",
    "database": "",
    "username": "",
    "password": null
  }
}
```

There is no username or password. Login cookies are stored in the system keyring
as `querypie:https://<host>`.

## Development

```sh
pip install -e ".[host,test]"
pytest
```
