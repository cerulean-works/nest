# The local-db PostgreSQL's internal CA (#432): the PostgreSQL image itself, for its
# openssl and its postgres user (the owner of the server key), with the script that
# keeps the certificate current. CI builds it on the same image as the postgres
# service (NEST_POSTGRES_IMAGE's default) and compose.dokploy.yaml pulls it by digest
# as the postgres-tls service (#467); compose.build.yaml builds it locally.
ARG BASE_IMAGE=postgres:17.12-bookworm
FROM ${BASE_IMAGE}
COPY nest-postgres-tls.sh /usr/local/bin/nest-postgres-tls
RUN chmod 0755 /usr/local/bin/nest-postgres-tls
ENTRYPOINT ["nest-postgres-tls"]
CMD ["watch"]
