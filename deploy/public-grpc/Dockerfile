# The gRPC gateway's scripts and Envoy template, baked into the image of the service
# that runs them (#246). compose.dokploy.yaml builds this once on the Envoy image
# (grpc-gateway, grpc-certificate-publisher) and once on the ACME client's image
# (grpc-certificates). Nothing is read from the code checkout at run time, so a
# redeploy that re-clones the checkout cannot empty /opt/nest-grpc in a running
# container, and a new revision of these files is a new image, which Compose
# recreates the service for.
ARG BASE_IMAGE=envoyproxy/envoy:v1.36.2
FROM ${BASE_IMAGE}
COPY gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh envoy.yaml.template /opt/nest-grpc/
