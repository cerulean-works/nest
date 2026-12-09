# The public gRPC services' scripts and Envoy template, baked into the image each
# of them runs (#246). A redeploy re-clones the checkout; a bind mount of this
# directory left a service the redeploy did not recreate with an empty
# /opt/nest-grpc. compose.dokploy.yaml builds it per service and project
# (`pull_policy: build`) on the pinned image that service runs, so a changed
# script gives a new image and Compose recreates that service.
ARG NEST_GRPC_BASE_IMAGE
FROM ${NEST_GRPC_BASE_IMAGE}
COPY --chmod=0444 envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh /opt/nest-grpc/
