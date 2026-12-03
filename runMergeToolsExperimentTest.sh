#!/bin/bash

cd "$(dirname "$0")"

if [ -f .env.local ]; then
  export $(grep -v '^#' .env.local | tr -d '\r' | xargs)
else
  echo "Error: .env.local file not found!"
  exit 1
fi

PREFIX=""
if [ -n "$CONTAINER_NAME_PREFIX" ]; then
  PREFIX="${CONTAINER_NAME_PREFIX}_"
fi

EXPERIMENT_NAME="test_$(date +"%Y_%m_%d_%H_%M")"
EXECUTION_FOLDER=${EXECUTIONS_DIR:-$PWD/executions}/$EXPERIMENT_NAME
OUTPUT_FOLDER=$EXECUTION_FOLDER/output
MERGE_ANALYSIS_FOLDER=$EXECUTION_FOLDER/mergeAnalysisOutput
IMAGE_NAME="${PREFIX}replication_env_test:latest"

EXECUTIONS_FLAG=""
if [ -n "$MERGE_EXECUTIONS" ]; then
  if ! [[ "$MERGE_EXECUTIONS" =~ ^[0-9]+$ ]] || [ "$MERGE_EXECUTIONS" -lt 1 ]; then
    echo "Invalid MERGE_EXECUTIONS: $MERGE_EXECUTIONS (use a positive integer)"
    exit 1
  fi
  EXECUTIONS_FLAG="--merge-executions $MERGE_EXECUTIONS"
fi

mkdir -p $OUTPUT_FOLDER
mkdir -p $MERGE_ANALYSIS_FOLDER
mkdir -p $EXECUTION_FOLDER/clonedRepositories

ANALYSIS_REPO_FLAG=""
if [ -n "$GITHUB_REPOSITORY" ]; then
  ANALYSIS_REPO_FLAG="-ar $GITHUB_REPOSITORY"
fi

echo "========================================"
echo "Executando Teste Rápido: $EXPERIMENT_NAME"
echo "Analysis Repo: ${GITHUB_REPOSITORY:-None}"
echo "Merge executions per scenario: ${MERGE_EXECUTIONS:-6 (default)}"
echo "Docker image name: $IMAGE_NAME"
echo "========================================"

docker build --pull -t "$IMAGE_NAME" .

LIMIT_ARGS=""
if [ -n "$DOCKER_CPUS" ]; then LIMIT_ARGS="$LIMIT_ARGS --cpus=$DOCKER_CPUS"; fi
if [ -n "$DOCKER_MEMORY" ]; then LIMIT_ARGS="$LIMIT_ARGS --memory=$DOCKER_MEMORY"; fi
if [ -n "$DOCKER_CPUSET" ]; then LIMIT_ARGS="$LIMIT_ARGS --cpuset-cpus=$DOCKER_CPUSET"; fi

DOCKER_ARGS="--rm $LIMIT_ARGS \
  -e HOST_USER_ID=$(id -u) \
  -e HOST_GROUP_ID=$(id -g) \
  -v $PWD/input:/opt/miningframework/input \
  -v $PWD/vendor:/opt/miningframework/dependencies \
  -v $MERGE_ANALYSIS_FOLDER:/opt/miningframework/mergeAnalysisOutput \
  -v $EXECUTION_FOLDER/clonedRepositories:/opt/miningframework/clonedRepositories \
  -v $OUTPUT_FOLDER:/opt/miningframework/output \
  $IMAGE_NAME"

echo "Starting Java Mining Test..."
docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModuleJava -t $THREADS -k -m 1 -e .java -a "${GITHUB_ACCESS_KEY}" -r 42 $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG input/test/test_java.csv mergeAnalysisOutput/java

echo "Starting Rust Mining Test..."
docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -t $THREADS -k -m 1 -e .rs -a "${GITHUB_ACCESS_KEY}" -r 42 $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG input/test/test_rs.csv mergeAnalysisOutput/rust

echo "Starting Javascript Mining Test..."
docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -t $THREADS -k -m 1 -e .js -a "${GITHUB_ACCESS_KEY}" -r 42 $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG input/test/test_js.csv mergeAnalysisOutput/js

echo "Starting Go Mining Test..."
docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -t $THREADS -k -m 1 -e .go -a "${GITHUB_ACCESS_KEY}" -r 42 $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG input/test/test_go.csv mergeAnalysisOutput/go

echo "Starting Python Mining Test..."
docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -t $THREADS -k -m 1 -e .py -a "${GITHUB_ACCESS_KEY}" -r 42 $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG input/test/test_py.csv mergeAnalysisOutput/python

echo "All Test Experiments Finished Successfully! Results are in $EXECUTION_FOLDER"