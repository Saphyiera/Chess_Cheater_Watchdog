# One image for Spark (master, workers, jobs, streaming) and the Python services.
FROM apache/spark:3.5.10-scala2.12-java17-python3-ubuntu

USER root
ARG STOCKFISH_URL=https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz
ARG MAVEN=https://repo1.maven.org/maven2

RUN apt-get -o Acquire::Check-Date=false update && apt-get install -y --no-install-recommends curl ca-certificates zstd make \
    && rm -rf /var/lib/apt/lists/* && ln -sf /usr/bin/python3 /usr/local/bin/python

# Stockfish 19 (universal binary picks the best code path for the CPU)
RUN curl -fsSL "$STOCKFISH_URL" -o /tmp/sf.tar.gz \
    && mkdir -p /tmp/sf && tar -xzf /tmp/sf.tar.gz -C /tmp/sf \
    && find /tmp/sf -type f -name 'stockfish*' ! -name '*.tar*' -perm -u+x -exec cp {} /usr/local/bin/stockfish \; \
    && chmod +x /usr/local/bin/stockfish && rm -rf /tmp/sf /tmp/sf.tar.gz \
    && echo "quit" | /usr/local/bin/stockfish | head -1

# Connector jars, baked in so jobs start offline: Kafka source for Structured Streaming, es-hadoop
RUN cd /opt/spark/jars \
    && curl -fsSLO $MAVEN/org/apache/spark/spark-sql-kafka-0-10_2.12/3.5.10/spark-sql-kafka-0-10_2.12-3.5.10.jar \
    && curl -fsSLO $MAVEN/org/apache/spark/spark-token-provider-kafka-0-10_2.12/3.5.10/spark-token-provider-kafka-0-10_2.12-3.5.10.jar \
    && curl -fsSLO $MAVEN/org/apache/kafka/kafka-clients/3.4.1/kafka-clients-3.4.1.jar \
    && curl -fsSLO $MAVEN/org/apache/commons/commons-pool2/2.11.1/commons-pool2-2.11.1.jar \
    && curl -fsSLO $MAVEN/org/elasticsearch/elasticsearch-spark-30_2.12/9.6.0/elasticsearch-spark-30_2.12-9.6.0.jar

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest==8.3.3 ruff==0.7.4
# review web app, in its own layer so adding it does not reinstall the rest
COPY requirements-ui.txt /tmp/requirements-ui.txt
RUN pip install --no-cache-dir -r /tmp/requirements-ui.txt httpx==0.27.2

WORKDIR /app
ENV PYTHONPATH=/app \
    PYSPARK_PYTHON=python3 \
    DATA_DIR=/data \
    STOCKFISH_PATH=/usr/local/bin/stockfish \
    PATH="/opt/spark/bin:/opt/spark/sbin:${PATH}"
COPY docker/spark-defaults.conf docker/log4j2.properties /opt/spark/conf/
COPY . /app
