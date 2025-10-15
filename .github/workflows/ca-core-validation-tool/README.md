# CA-Core+ Validation Tool for CI v1.0

This tool performs validation of FHIR resources against the CA-Core+ IG. It consists of a Python script that performs validation on a directory of FHIR resources, which may be ran locally, and a GitHub Action configuration that runs the Python script per commit or pull request.

## Usage

If running locally, make sure Docker is installed and running. You will also need Python 3.11 or higher installed.

If running on GitHub Actions, make sure the `TH_INFOWAY_TS_API_KEY` secret is set to your Infoway Terminology Server API key.

## Validating against a different version of CA-Core+

To current version of CA-Core+ being validated against is set in `./validate-fhir/ca.core.validation.interceptor/hapi.application.yaml`. To use a different version, change the `version` key under `ca_infoway_io_core` to the desired version. Please note that you may need to add/update the versions of any dependencies above it.

## Handling custom canonical domains

If any resource references an external canonical URL, the Validator Tool will attempt to resolve the reference through the internet. If it fails to resolve, the Validator Tool will note a failure, which may not be desired behavior. You may configure certain URLs to be only resolved internally by adding them to the `logical_urls` key in `./validate-fhir/ca.core.validation.interceptor/hapi.application.yaml`.


## settings.json

The Validator Tool uses a `settings.json` file to store configuration settings. This file is located in the root directory of the Validator Tool. The file is a JSON file with the following structure:

```json
{
  "input_dir": "input",
  "ignore": [
    "path/to/file.json",
    "path/to/directory/"
  ],
}
```

The `input_dir` key specifies the directory containing the FHIR resources to validate. This directory should be relative to the root of the repository.

The `ignore` key is a list of files or directories to skip. Each path will be treated as relative to `input_dir`.
