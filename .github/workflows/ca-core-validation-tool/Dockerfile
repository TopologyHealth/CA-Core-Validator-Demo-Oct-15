###### v1.0

# Stage 1: compile the interceptor module for our validation rules
FROM maven:3.9.9-eclipse-temurin-17 AS builder
WORKDIR /build

COPY ca.core.validation.interceptor/pom.xml .
COPY ca.core.validation.interceptor/src ./src

# Skipping tests here to reduce build time
RUN mvn -B -q --no-transfer-progress package -DskipTests

# Stage 2: assemble the runtime image
FROM hapiproject/hapi:v8.4.0-2

COPY --from=builder \
    /build/target/classes \
    /app/extra-classes

COPY ca.core.validation.interceptor/hapi.application.yaml /app/config/application.yaml