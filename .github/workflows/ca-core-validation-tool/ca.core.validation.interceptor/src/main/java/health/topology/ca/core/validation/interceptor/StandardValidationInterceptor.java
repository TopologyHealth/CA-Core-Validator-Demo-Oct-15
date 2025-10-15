////// v1.0

/*
 * -----------------------------------------------------------------------------
 * StandardValidationInterceptor.java
 *
 * This interceptor has been configured so that any FHIR resource that passes
 * its validation can bereasonably be expected to be compatible with standard 
 * FHIR server implementations.
 * -----------------------------------------------------------------------------
 */

package health.topology.ca.core.validation.interceptor;

import ca.uhn.fhir.context.FhirContext;
import ca.uhn.fhir.rest.server.interceptor.RequestValidatingInterceptor;
import ca.uhn.fhir.interceptor.api.Interceptor;
import ca.uhn.fhir.jpa.api.config.JpaStorageSettings;
import ca.uhn.fhir.jpa.api.dao.DaoRegistry;
import ca.uhn.fhir.jpa.config.JpaConfig;
import ca.uhn.fhir.jpa.config.ValidationSupportConfig;
import ca.uhn.fhir.jpa.dao.JpaPersistedResourceValidationSupport;

import org.hl7.fhir.common.hapi.validation.support.ValidationSupportChain;
import org.hl7.fhir.common.hapi.validation.validator.FhirInstanceValidator;
import org.hl7.fhir.common.hapi.validation.support.CommonCodeSystemsTerminologyService;
import org.hl7.fhir.common.hapi.validation.support.InMemoryTerminologyServerValidationSupport;
import org.hl7.fhir.common.hapi.validation.support.RemoteTerminologyServiceValidationSupport;
import org.hl7.fhir.common.hapi.validation.support.SnapshotGeneratingValidationSupport;

import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.stream.Collectors;

import ca.uhn.fhir.validation.ValidationResult;
import ca.uhn.fhir.validation.SingleValidationMessage;
import ca.uhn.fhir.validation.ResultSeverityEnum;
import ca.uhn.fhir.rest.server.interceptor.ValidationResultEnrichingInterceptor;
import ca.uhn.fhir.rest.api.server.RequestDetails;

import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.beans.factory.config.AutowireCapableBeanFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Configuration;
import org.springframework.stereotype.Component;

import ca.uhn.fhir.rest.client.api.IClientInterceptor;
import ca.uhn.fhir.rest.client.api.IHttpRequest;
import ca.uhn.fhir.rest.client.api.IHttpResponse;

import java.io.UnsupportedEncodingException;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.stream.Collectors;
import java.net.URI;
import java.net.URLEncoder;

import org.hl7.fhir.common.hapi.validation.support.RemoteTerminologyServiceValidationSupport;
import ca.uhn.fhir.context.FhirContext;
import ca.uhn.fhir.context.support.*;
import org.hl7.fhir.instance.model.api.IBaseResource;
import jakarta.annotation.Nullable;
import jakarta.annotation.PostConstruct;

@Component
@Interceptor
public class StandardValidationInterceptor extends RequestValidatingInterceptor {

  // List of HAPI validator message IDs to ignore.
  private static final Set<String> IGNORED_MESSAGE_IDS = Set.of(
      // "Terminology_PassThrough_NotAvailable",
      // "Binding_NoValid_Unknown",
      // "VALIDATION_HL7_WG_NEEDED",
      // "Profile_Unknown"
      "HAPI-0902");

  private final FhirContext ctx;

  public StandardValidationInterceptor(
      FhirContext ctx,
      @Qualifier(JpaConfig.JPA_VALIDATION_SUPPORT) IValidationSupport jpaValidationSupport,
      @Value("${th.infoway_ts_api_key:}") String terminologyApiKey) {

    this.ctx = ctx;

    if (terminologyApiKey == null || terminologyApiKey.isBlank()) {
      throw new IllegalStateException("th.infoway_ts_api_key");
    }

    var snomedTx = new SnomedOnlyRemoteTxSupport(ctx, "https://tx.fhir.org/r4");

    var remoteTx = new RemoteTerminologyServiceValidationSupport(ctx, "https://terminologystandardsservice.ca/tx/fhir");
    remoteTx.addClientInterceptor(
        new ca.uhn.fhir.rest.client.interceptor.SimpleRequestHeaderInterceptor("Api-Key",
            terminologyApiKey));
    remoteTx.addClientInterceptor(new StripFalseSummaryInterceptor());
    remoteTx.addClientInterceptor(new ca.uhn.fhir.rest.client.interceptor.LoggingInterceptor(false));

    ValidationSupportChain chain = new ValidationSupportChain(
        new DefaultProfileValidationSupport(ctx),
        jpaValidationSupport,
        new SnapshotGeneratingValidationSupport(ctx),
        new InMemoryTerminologyServerValidationSupport(ctx),
        snomedTx,
        remoteTx,
        new CommonCodeSystemsTerminologyService(ctx));

    FhirInstanceValidator validator = new FhirInstanceValidator(chain);

    this.setValidatorModules(List.of(validator));

    this.setAddResponseOutcomeHeaderOnSeverity(ResultSeverityEnum.WARNING);

    // Keep this value high enough to cover a large number of validation issues
    // but not so high as to exceed typical HTTP server header limits.
    this.setMaximumHeaderLength(12_000);
  }

  /**
   * Filter validation messages *before* the framework decides whether to fail.
   */
  @Override
  protected ValidationResult validate(String requestBody, RequestDetails requestDetails) {
    ValidationResult original = super.validate(requestBody, requestDetails);
    if (original == null) {
      return null; // nothing to validate (e.g., read/search)
    }

    // Filter out ignored message IDs
    List<SingleValidationMessage> kept = original.getMessages().stream()
        .filter(m -> {
          String id = m.getMessageId(); // may be null
          return id == null || !IGNORED_MESSAGE_IDS.contains(id);
        })
        .collect(Collectors.toList());

    ValidationResult filtered = new ValidationResult(ctx, kept);

    // Make sure downstream pieces reflect the filtered result, not the raw one.
    ValidationResultEnrichingInterceptor.addValidationResultToRequestDetails(requestDetails, filtered);

    return filtered;
  }

  /**
   * Client-side interceptor that removes `_summary=false` from the request URI.
   * It leaves all other `_summary` values (true, text, data, count, none) intact.
   */
  private static final class StripFalseSummaryInterceptor implements IClientInterceptor {
    @Override
    public void interceptRequest(IHttpRequest req) {
      final String original = req.getUri();
      final URI uri = URI.create(original);
      final String rawQuery = uri.getRawQuery();
      // Print out the original request for debugging purposes
      System.out.println("Original request: " + original);
      if (rawQuery == null || rawQuery.isEmpty())
        return;

      // Split the raw query. Keep tokens verbatim to avoid re-encoding.
      String[] tokens = rawQuery.split("&");
      StringBuilder kept = new StringBuilder();
      for (String tok : tokens) {
        final int eq = tok.indexOf('=');
        final String nameRaw = (eq >= 0) ? tok.substring(0, eq) : tok;
        final String valRaw = (eq >= 0) ? tok.substring(eq + 1) : "";

        String name, value;
        try {
          name = URLDecoder.decode(nameRaw, StandardCharsets.UTF_8.name());
        } catch (UnsupportedEncodingException e) {
          name = nameRaw;
        }
        try {
          value = URLDecoder.decode(valRaw, StandardCharsets.UTF_8.name());
        } catch (UnsupportedEncodingException e) {
          value = valRaw;
        }

        // drop _summary=false (case-insensitive on value)
        if (name.equals("_summary") && "false".equalsIgnoreCase(value)) {
          continue;
        }

        if (kept.length() > 0)
          kept.append('&');
        kept.append(tok); // append the original raw token unchanged
      }

      // Rebuild the URI string manually from raw parts to avoid any implicit
      // re-encoding.
      try {
        StringBuilder rebuilt = new StringBuilder();
        if (uri.getScheme() != null) {
          rebuilt.append(uri.getScheme()).append(":");
        }
        // Preserve leading '//' + authority if present
        if (uri.getRawAuthority() != null) {
          rebuilt.append("//").append(uri.getRawAuthority());
        }
        if (uri.getRawPath() != null) {
          rebuilt.append(uri.getRawPath());
        }
        String newQuery = kept.toString();
        if (!newQuery.isEmpty()) {
          rebuilt.append('?').append(newQuery);
        }
        if (uri.getRawFragment() != null) {
          rebuilt.append('#').append(uri.getRawFragment());
        }
        req.setUri(rebuilt.toString());
      } catch (Exception ignore) {
      }
    }

    @Override
    public void interceptResponse(IHttpResponse theResponse) {
      // no-op
    }
  }

  private final class SnomedOnlyRemoteTxSupport extends RemoteTerminologyServiceValidationSupport {
    public SnomedOnlyRemoteTxSupport(FhirContext ctx, String baseUrl) {
      super(ctx, baseUrl);
    }

    private static boolean isSnomedSystem(@Nullable String system) {
      return system != null && system.startsWith("http://snomed.info/sct");
    }

    private static boolean isSnomedUrl(@Nullable String url) {
      return url != null && url.startsWith("http://snomed.info/sct");
    }

    @Override
    public CodeValidationResult validateCode(ValidationSupportContext c, ConceptValidationOptions o,
        String system, String code, String display, String valueSetUrl) {
      if (isSnomedSystem(system) || isSnomedUrl(valueSetUrl)) {
        return super.validateCode(c, o, system, code, display, valueSetUrl);
      }
      return null; // let the next support in the chain handle non-SNOMED
    }

    @Override
    public CodeValidationResult validateCodeInValueSet(ValidationSupportContext c, ConceptValidationOptions o,
        String system, String code, String display, IBaseResource valueSet) {
      String vsUrl = DefaultProfileValidationSupport.getConformanceResourceUrl(getFhirContext(), valueSet);
      if (isSnomedSystem(system) || isSnomedUrl(vsUrl)) {
        return super.validateCodeInValueSet(c, o, system, code, display, valueSet);
      }
      return null;
    }

    @Override
    public boolean isCodeSystemSupported(ValidationSupportContext c, String system) {
      return isSnomedSystem(system) && super.isCodeSystemSupported(c, system);
    }

    @Override
    public IBaseResource fetchCodeSystem(String system) {
      return isSnomedSystem(system) ? super.fetchCodeSystem(system) : null;
    }

    @Override
    public boolean isValueSetSupported(ValidationSupportContext c, String url) {
      return isSnomedUrl(url) && super.isValueSetSupported(c, url);
    }

    @Override
    public IBaseResource fetchValueSet(String url) {
      return isSnomedUrl(url) ? super.fetchValueSet(url) : null;
    }
  }
}