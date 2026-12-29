# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""o19_preflight — OSCAR 19 -> CARLOS migration feasibility check
(experimental).

Runs the go/no-go gate of docs/oscar19-to-carlos-migration-plan.md section 6.1
in two modes with identical checks:

* ASSESSMENT MODE (standalone, at the clinic): copy THIS ONE FILE to the
  OSCAR 19 server and run it against the live database before any backup is
  shipped. It is deliberately self-contained and runs on the old Python 3
  found on 2014-era Ubuntu — Python 3.4 and newer (no f-strings, no
  annotations, stdlib only) — and talks to MySQL by shelling out to the
  mysql/mariadb command-line client:

      python3 o19_preflight.py --db oscar --mysql-cmd mysql \\
          --mysql-arg=-uroot --mysql-password-file /root/.o19pw \\
          --properties /path/to/oscar.properties --province on

  Add `--digests o19-digests.json` and ship that file in the bundle: it
  carries a content digest of every table, which is what lets the CARLOS
  host prove the dump, the transfer and the restore carried every VALUE
  rather than merely the right number of rows. It costs one full scan.

  (--mysql-arg values start with '-', so the =form is required; the
  password travels via MYSQL_PWD from --mysql-password-file, never argv —
  a bare interactive -p would prompt once per query and is refused.
  --province on|bc selects the provincial profile the checks assume,
  default on.)

* IMPORT MODE: `carlos-ctl import-o19` imports this module and calls
  run_checks() against the restored o19_import staging schema, passing the
  full schema manifest for column-level checks.

Exit codes: 0 = go; 1 = go-with-acknowledgements (blockers exist but every
one names the --accept flag that clears it); 2 = no-go (a blocker needs
remediation, not a flag); 3 = the check itself could not run (bad
arguments, unreadable file, database error) — never confused with a
verdict. Blocker classes this mode can acknowledge (--accept, repeatable):
archived-forms, unknown-as-archive, olis-gone, dropped-columns,
carry-credentials (B9 — live OAuth consumer secrets or signing keys the
copy would carry verbatim; rotate or verify them before go-live),
charset-repair (apply a lossless repair per value),
keep-unrepairable-text (carry the source text when a repair cannot be
verified), appointment-status-codes (carry a clinic's own meaning for
a status code CARLOS defines, or a code differing from one only by
letter case), and locked-notes (B4 — CARLOS has no note lock, so the
notes the source locked are readable by everyone who can read the chart;
the flag and the old note password are copied unchanged). The
remaining import-side sign-offs belong to phases this mode never runs.
The JSON report (--json) is the machine contract.

Migration output should receive a technical review — verification report,
spot checks, UI smoke — before clinical use.

The data between the GENERATED markers is a copy of the preflight
manifest carlos-emr ships (/usr/share/carlos-emr/o19-manifest/
o19_preflight.json, generated in the carlos-emr repository by
scripts/migration/o19/generate_manifests.py) — do not edit it by hand. In
import mode the installed manifest is loaded over it (load_manifest); for
a standalone assessment, `carlos-ctl o19-preflight --write-standalone
FILE` writes the copy to carry to the clinic with the installed manifest
inlined, so the assessment and the import agree on every ruling.
"""

from __future__ import print_function

import argparse
import datetime
import json
import os
import re
import shlex
import subprocess
import sys

# === BEGIN GENERATED DATA (generate_manifests.py) ===
SCHEMA_MAP_VERSION = 'o19map-14+6931ec59'
O19_PROFILE = 'on'
SUPPORTED_PROVINCES = ['on', 'bc']
REQUIRED_TABLES = [
    'Facility',
    'clinic',
    'provider',
    'security',
    'secRole',
    'secUserRole',
    'secObjPrivilege',
    'secObjectName',
    'program',
    'program_provider',
    'provider_facility',
    'preventions',
    'eform',
    'property',
]
PATIENT_DATA_TABLES = [
    'DrugDispensing',
    'DrugDispensingMapping',
    'Eyeform',
    'EyeformConsultationReport',
    'EyeformFollowUp',
    'EyeformOcularProcedure',
    'EyeformSpecsHistory',
    'EyeformTestBook',
    'IntegratorConsent',
    'IntegratorConsentComplexExitInterview',
    'IntegratorConsentShareDataMap',
    'OcanClientForm',
    'OcanClientFormData',
    'OcanStaffForm',
    'OcanStaffFormData',
    'OcanSubmissionLog',
    'PHRVerification',
    'bed_demographic',
    'bed_demographic_historical',
    'bed_demographic_status',
    'complaint',
    'demographicSite',
    'formAR',
    'formAdf',
    'formBCAR2007',
    'formIntakeHx',
    'formONAR',
    'formONAREnhanced',
    'formONAREnhancedRecord',
    'formONAREnhancedRecordExt1',
    'formONAREnhancedRecordExt2',
    'formType2Diabetes',
    'form_hsfo_visit',
    'formfollowup',
    'formovulation',
    'functionalCentreAdmission',
    'group_note_link',
    'hsfo_patient',
    'incident',
    'indivoDocs',
    'intake',
    'intake_answer',
    'intake_answer_element',
    'oncall_questionnaire',
    'oscar_annotations',
    'phr_actions',
    'phr_document_ext',
    'phr_documents',
    'preventionsBilling',
    'resident_oscarMsg',
    'room_demographic',
    'sharing_document_export',
    'sharing_exported_doc',
    'sharing_mapping_edoc',
    'sharing_mapping_eform',
    'sharing_mapping_misc',
    'sharing_patient_document',
    'sharing_patient_network',
    'sharing_patient_policy_consent',
]
KNOWN_TABLES = {
    'AppDefinition': 'copy',
    'AppUser': 'copy',
    'AppointmentSearch': 'copy',
    'BORNPathwayMapping': 'drop',
    'BornTransmissionLog': 'archive',
    'CVCImmunization': 'copy',
    'CVCMapping': 'copy',
    'CVCMedication': 'copy',
    'CVCMedicationGTIN': 'copy',
    'CVCMedicationLotNumber': 'copy',
    'CdsClientForm': 'copy',
    'CdsClientFormData': 'copy',
    'CdsFormOption': 'reference',
    'CdsHospitalisationDays': 'copy',
    'ClientLink': 'copy',
    'Consent': 'copy',
    'Contact': 'copy',
    'ContactSpecialty': 'reference',
    'ContactType': 'archive',
    'CtlRelationships': 'reference',
    'DHIRSubmissionLog': 'copy',
    'DemographicContact': 'copy',
    'Department': 'copy',
    'DigitalSignature': 'copy',
    'DocumentExtraReviewer': 'copy',
    'DrugDispensing': 'archive',
    'DrugDispensingMapping': 'archive',
    'DrugProduct': 'copy',
    'DrugProductTemplate': 'archive',
    'EFormDocs': 'copy',
    'EFormReportTool': 'copy',
    'EncounterType': 'archive',
    'Episode': 'copy',
    'Eyeform': 'archive',
    'EyeformConsultationReport': 'archive',
    'EyeformFollowUp': 'archive',
    'EyeformMacro': 'archive',
    'EyeformOcularProcedure': 'archive',
    'EyeformProcedureBook': 'archive',
    'EyeformSpecsHistory': 'archive',
    'EyeformTestBook': 'archive',
    'Facility': 'copy',
    'FaxClientLog': 'copy',
    'FlowSheetUserCreated': 'copy',
    'Flowsheet': 'copy',
    'FunctionalCentre': 'copy',
    'GroupNoteLink': 'copy',
    'HL7HandlerMSHMapping': 'merge',
    'HRMCategory': 'merge',
    'HRMDocument': 'copy',
    'HRMDocumentComment': 'copy',
    'HRMDocumentSubClass': 'copy',
    'HRMDocumentToDemographic': 'copy',
    'HRMDocumentToProvider': 'copy',
    'HRMProviderConfidentialityStatement': 'copy',
    'HRMSubClass': 'copy',
    'HnrDataValidation': 'copy',
    'ISO36612': 'copy',
    'Icd9Synonym': 'merge',
    'Institution': 'copy',
    'InstitutionDepartment': 'copy',
    'IntegratorConsent': 'archive',
    'IntegratorConsentComplexExitInterview': 'archive',
    'IntegratorConsentShareDataMap': 'archive',
    'IntegratorControl': 'drop',
    'IntegratorProgress': 'drop',
    'IntegratorProgressItem': 'drop',
    'IssueGroup': 'copy',
    'IssueGroupIssues': 'copy',
    'LookupList': 'merge',
    'LookupListItem': 'merge',
    'MyGroupAccessRestriction': 'copy',
    'MyGroupProgram': 'archive',
    'OLISProviderPreferences': 'archive',
    'OLISRequestNomenclature': 'drop',
    'OLISResultNomenclature': 'drop',
    'OLISSystemPreferences': 'archive',
    'ORNCkdScreeningReportLog': 'archive',
    'ORNPreImplementationReportLog': 'archive',
    'OcanClientForm': 'archive',
    'OcanClientFormData': 'archive',
    'OcanConnexOption': 'archive',
    'OcanFormOption': 'archive',
    'OcanStaffForm': 'archive',
    'OcanStaffFormData': 'archive',
    'OcanSubmissionLog': 'archive',
    'OscarCode': 'merge',
    'OscarJob': 'reference',
    'OscarJobType': 'reference',
    'PHRVerification': 'archive',
    'PageMonitor': 'copy',
    'PreventionReport': 'copy',
    'PreventionsLotNrs': 'copy',
    'PrintResourceLog': 'copy',
    'ProductLocation': 'archive',
    'ProgramContactType': 'archive',
    'ProgramEncounterType': 'archive',
    'ProviderPreference': 'copy',
    'ProviderPreferenceAppointmentScreenEForm': 'copy',
    'ProviderPreferenceAppointmentScreenForm': 'copy',
    'ProviderPreferenceAppointmentScreenQuickLink': 'copy',
    'RemoteDataLog': 'copy',
    'RemoteIntegratedDataCopy': 'drop',
    'RemoteReferral': 'copy',
    'ResourceStorage': 'copy',
    'SecurityArchive': 'copy',
    'SecurityToken': 'archive',
    'SentToPHRTracking': 'archive',
    'ServiceAccessToken': 'copy',
    'ServiceClient': 'copy',
    'ServiceRequestToken': 'archive',
    'SystemMessage': 'copy',
    'access_type': 'copy',
    'admission': 'copy',
    'agency': 'copy',
    'allergies': 'copy',
    'app_lookuptable': 'merge',
    'app_lookuptable_fields': 'merge',
    'app_module': 'archive',
    'appointment': 'copy',
    'appointmentArchive': 'copy',
    'appointmentType': 'copy',
    'appointment_status': 'merge',
    'batchEligibility': 'reference',
    'batch_billing': 'copy',
    'bed': 'copy',
    'bed_check_time': 'archive',
    'bed_demographic': 'archive',
    'bed_demographic_historical': 'archive',
    'bed_demographic_status': 'archive',
    'bed_type': 'copy',
    'billactivity': 'copy',
    'billcenter': 'merge',
    'billing': 'copy',
    'billing_on_3rdPartyAddress': 'copy',
    'billing_on_cheader1': 'copy',
    'billing_on_cheader2': 'copy',
    'billing_on_diskname': 'copy',
    'billing_on_eareport': 'copy',
    'billing_on_errorCode': 'reference',
    'billing_on_ext': 'copy',
    'billing_on_favourite': 'copy',
    'billing_on_filename': 'copy',
    'billing_on_header': 'copy',
    'billing_on_item': 'copy',
    'billing_on_item_payment': 'copy',
    'billing_on_payment': 'copy',
    'billing_on_premium': 'copy',
    'billing_on_proc': 'copy',
    'billing_on_repo': 'copy',
    'billing_on_transaction': 'copy',
    'billing_payment_type': 'merge',
    'billingdetail': 'copy',
    'billinginr': 'copy',
    'billingperclimit': 'copy',
    'billingreferral': 'copy',
    'billingservice': 'merge',
    'caisi_form': 'copy',
    'caisi_form_data': 'copy',
    'caisi_form_data_tmpsave': 'copy',
    'caisi_form_instance': 'copy',
    'caisi_form_instance_tmpsave': 'drop',
    'caisi_form_question': 'archive',
    'caisi_role': 'copy',
    'casemgmt_cpp': 'copy',
    'casemgmt_issue': 'copy',
    'casemgmt_issue_notes': 'copy',
    'casemgmt_note': 'copy',
    'casemgmt_note_ext': 'copy',
    'casemgmt_note_link': 'copy',
    'casemgmt_note_lock': 'copy',
    'casemgmt_tmpsave': 'copy',
    'client_image': 'copy',
    'client_referral': 'copy',
    'clinic': 'copy',
    'clinic_location': 'copy',
    'clinic_nbr': 'copy',
    'complaint': 'archive',
    'config_Immunization': 'reference',
    'consentType': 'merge',
    'consultResponseDoc': 'copy',
    'consultationRequestExt': 'copy',
    'consultationRequestExtArchive': 'copy',
    'consultationRequests': 'copy',
    'consultationRequestsArchive': 'copy',
    'consultationResponse': 'copy',
    'consultationServices': 'merge',
    'consultdocs': 'copy',
    'country_codes': 'reference',
    'cr_cert': 'drop',
    'cr_iprange': 'drop',
    'cr_machine': 'drop',
    'cr_policy': 'drop',
    'cr_securityquestion': 'drop',
    'cr_user': 'drop',
    'cr_userrole': 'drop',
    'criteria': 'copy',
    'criteria_selection_option': 'copy',
    'criteria_type': 'merge',
    'criteria_type_option': 'merge',
    'cssStyles': 'copy',
    'ctl_billingservice': 'merge',
    'ctl_billingservice_premium': 'merge',
    'ctl_billingtype': 'copy',
    'ctl_diagcode': 'merge',
    'ctl_doc_class': 'merge',
    'ctl_doctype': 'merge',
    'ctl_document': 'copy',
    'ctl_frequency': 'merge',
    'ctl_specialinstructions': 'merge',
    'custom_filter': 'copy',
    'custom_filter_assignees': 'copy',
    'custom_filter_providers': 'copy',
    'dashboard': 'copy',
    'dataExport': 'copy',
    'default_issue': 'copy',
    'default_role_access': 'copy',
    'demographic': 'copy',
    'demographicArchive': 'copy',
    'demographicExt': 'copy',
    'demographicExtArchive': 'copy',
    'demographicPharmacy': 'copy',
    'demographicQueryFavourites': 'copy',
    'demographicSets': 'copy',
    'demographicSite': 'archive',
    'demographic_merged': 'copy',
    'demographicaccessory': 'copy',
    'demographiccust': 'copy',
    'demographiccustArchive': 'copy',
    'demographicstudy': 'copy',
    'desannualreviewplan': 'copy',
    'desaprisk': 'copy',
    'diagnosticcode': 'reference',
    'diseases': 'copy',
    'doc_category': 'archive',
    'doc_manager': 'archive',
    'document': 'copy',
    'documentDescriptionTemplate': 'reference',
    'document_storage': 'copy',
    'drugReason': 'copy',
    'drugs': 'copy',
    'dsGuidelineProviderMap': 'copy',
    'dsGuidelines': 'copy',
    'dx_associations': 'copy',
    'dxresearch': 'copy',
    'eChart': 'copy',
    'eform': 'copy',
    'eform_data': 'copy',
    'eform_groups': 'copy',
    'eform_values': 'copy',
    'encounter': 'copy',
    'encounterForm': 'merge',
    'encounterWindow': 'copy',
    'encountertemplate': 'merge',
    'erefer_attachment': 'copy',
    'erefer_attachment_data': 'copy',
    'eyeform_macro_billing': 'archive',
    'eyeform_macro_def': 'archive',
    'facility_message': 'copy',
    'favorites': 'copy',
    'favoritesprivilege': 'copy',
    'fax_config': 'reference',
    'faxes': 'copy',
    'fileUploadCheck': 'copy',
    'flowsheet_customization': 'copy',
    'flowsheet_drug': 'copy',
    'flowsheet_dx': 'copy',
    'form': 'copy',
    'form2MinWalk': 'copy',
    'formAR': 'archive',
    'formAdf': 'archive',
    'formAdfV2': 'copy',
    'formAlpha': 'copy',
    'formAnnual': 'copy',
    'formAnnualV2': 'copy',
    'formBCAR2007': 'archive',
    'formBCAR2020': 'copy',
    'formBCAR2020Data': 'copy',
    'formBCAR2020Text': 'copy',
    'formBCHP': 'copy',
    'formBPMH': 'copy',
    'formCESD': 'copy',
    'formCaregiver': 'copy',
    'formConsult': 'copy',
    'formCostQuestionnaire': 'copy',
    'formCounseling': 'copy',
    'formDischargeSummary': 'copy',
    'formFalls': 'copy',
    'formGripStrength': 'copy',
    'formGrowth0_36': 'copy',
    'formGrowthChart': 'copy',
    'formHomeFalls': 'copy',
    'formImmunAllergy': 'copy',
    'formIntakeHx': 'archive',
    'formIntakeInfo': 'copy',
    'formInternetAccess': 'copy',
    'formInvoice': 'copy',
    'formLabReq': 'copy',
    'formLabReq07': 'copy',
    'formLabReq10': 'copy',
    'formLateLifeFDIDisability': 'copy',
    'formLateLifeFDIFunction': 'copy',
    'formMMSE': 'copy',
    'formMentalHealth': 'copy',
    'formMentalHealthForm1': 'copy',
    'formMentalHealthForm14': 'copy',
    'formMentalHealthForm42': 'copy',
    'formNoShowPolicy': 'copy',
    'formONAR': 'archive',
    'formONAREnhanced': 'archive',
    'formONAREnhancedRecord': 'archive',
    'formONAREnhancedRecordExt1': 'archive',
    'formONAREnhancedRecordExt2': 'archive',
    'formPalliativeCare': 'copy',
    'formPeriMenopausal': 'copy',
    'formPositionHazard': 'copy',
    'formRhImmuneGlobulin': 'copy',
    'formRourke': 'copy',
    'formRourke2006': 'copy',
    'formRourke2009': 'copy',
    'formRourke2017': 'copy',
    'formSF36': 'copy',
    'formSF36Caregiver': 'copy',
    'formSatisfactionScale': 'copy',
    'formSelfAdministered': 'copy',
    'formSelfAssessment': 'copy',
    'formSelfEfficacy': 'copy',
    'formSelfManagement': 'copy',
    'formTreatmentPref': 'copy',
    'formType2Diabetes': 'archive',
    'formVTForm': 'copy',
    'form_boolean_value': 'copy',
    'form_hsfo2_visit': 'copy',
    'form_hsfo_visit': 'archive',
    'formchf': 'copy',
    'formfollowup': 'archive',
    'formovulation': 'archive',
    'formreceptionassessment': 'copy',
    'frm_labreq_preset': 'merge',
    'functionalCentreAdmission': 'archive',
    'functional_user_type': 'copy',
    'groupMembers_tbl': 'copy',
    'group_note_link': 'archive',
    'groups_tbl': 'copy',
    'gstControl': 'reference',
    'hash_audit': 'copy',
    'health_safety': 'copy',
    'hl7TextInfo': 'copy',
    'hl7TextMessage': 'copy',
    'hsfo2_patient': 'copy',
    'hsfo2_system': 'copy',
    'hsfo_patient': 'archive',
    'hsfo_recommit_schedule': 'copy',
    'hsfo_system': 'archive',
    'icd10': 'merge',
    'icd9': 'merge',
    'ichppccode': 'merge',
    'immunizations': 'copy',
    'incident': 'archive',
    'incomingLabRules': 'copy',
    'indicatorTemplate': 'copy',
    'indivoDocs': 'archive',
    'intake': 'archive',
    'intake_answer': 'archive',
    'intake_answer_element': 'archive',
    'intake_answer_validation': 'archive',
    'intake_node': 'archive',
    'intake_node_js': 'archive',
    'intake_node_label': 'archive',
    'intake_node_template': 'archive',
    'intake_node_type': 'archive',
    'issue': 'copy',
    'joint_admissions': 'copy',
    'labPatientPhysicianInfo': 'copy',
    'labReportInformation': 'copy',
    'labRequestReportLink': 'copy',
    'labTestResults': 'copy',
    'log': 'copy',
    'log_letters': 'copy',
    'lst_aboriginal': 'archive',
    'lst_actions_content': 'archive',
    'lst_admission_status': 'copy',
    'lst_bed_type': 'archive',
    'lst_casestatus': 'archive',
    'lst_complaint_method': 'archive',
    'lst_complaint_outcome': 'archive',
    'lst_complaint_section': 'archive',
    'lst_complaint_source': 'archive',
    'lst_complaint_subsection': 'archive',
    'lst_componentofservice': 'archive',
    'lst_country': 'archive',
    'lst_cursleeparrangement': 'archive',
    'lst_discharge_reason': 'copy',
    'lst_documentcategory': 'archive',
    'lst_documenttype': 'archive',
    'lst_encounter_type': 'archive',
    'lst_family_relationship': 'archive',
    'lst_field_category': 'copy',
    'lst_fieldtype': 'archive',
    'lst_gender': 'merge',
    'lst_incident_clientissues': 'archive',
    'lst_incident_disposition': 'archive',
    'lst_incident_nature': 'archive',
    'lst_incident_others': 'archive',
    'lst_intake_reject_reason': 'archive',
    'lst_language': 'archive',
    'lst_lengthofhomeless': 'archive',
    'lst_livedbefore': 'archive',
    'lst_message_type': 'archive',
    'lst_operator': 'archive',
    'lst_organization': 'copy',
    'lst_orgcd': 'copy',
    'lst_program_type': 'copy',
    'lst_province': 'archive',
    'lst_reason_notsign': 'archive',
    'lst_reasonforhomeless': 'archive',
    'lst_reasonforservice': 'archive',
    'lst_reasonnoadmit': 'archive',
    'lst_referredby': 'archive',
    'lst_referredto': 'archive',
    'lst_room_type': 'archive',
    'lst_sector': 'copy',
    'lst_service_restriction': 'copy',
    'lst_shelter': 'archive',
    'lst_shelter_standards': 'archive',
    'lst_sourceincome': 'archive',
    'lst_statusincanada': 'archive',
    'lst_title': 'archive',
    'lst_transportation_type': 'archive',
    'mdsMSH': 'copy',
    'mdsNTE': 'copy',
    'mdsOBR': 'copy',
    'mdsOBX': 'copy',
    'mdsPID': 'copy',
    'mdsPV1': 'copy',
    'mdsZCL': 'drop',
    'mdsZCT': 'drop',
    'mdsZFR': 'copy',
    'mdsZLB': 'copy',
    'mdsZMC': 'copy',
    'mdsZMN': 'copy',
    'mdsZRG': 'copy',
    'measurementCSSLocation': 'copy',
    'measurementGroup': 'merge',
    'measurementGroupStyle': 'merge',
    'measurementMap': 'merge',
    'measurementType': 'merge',
    'measurementTypeDeleted': 'copy',
    'measurements': 'copy',
    'measurementsDeleted': 'copy',
    'measurementsExt': 'copy',
    'messagelisttbl': 'copy',
    'messagetbl': 'copy',
    'msgDemoMap': 'copy',
    'mygroup': 'copy',
    'onCallClinicDates': 'archive',
    'oncall_questionnaire': 'archive',
    'oscarKeys': 'copy',
    'oscar_annotations': 'archive',
    'oscar_msg_type': 'reference',
    'oscarcommlocations': 'reference',
    'other_id': 'copy',
    'partial_date': 'copy',
    'patientLabRouting': 'copy',
    'pharmacyInfo': 'copy',
    'phr_actions': 'archive',
    'phr_document_ext': 'archive',
    'phr_documents': 'archive',
    'pmm_log': 'copy',
    'prescribe': 'copy',
    'prescription': 'copy',
    'preventions': 'copy',
    'preventionsBilling': 'archive',
    'preventionsExt': 'copy',
    'professionalSpecialists': 'copy',
    'program': 'copy',
    'programSignature': 'copy',
    'program_access': 'copy',
    'program_access_roles': 'copy',
    'program_client_restriction': 'copy',
    'program_clientstatus': 'copy',
    'program_functional_user': 'copy',
    'program_provider': 'copy',
    'program_provider_team': 'copy',
    'program_queue': 'copy',
    'program_team': 'copy',
    'property': 'merge',
    'provider': 'copy',
    'providerArchive': 'copy',
    'providerExt': 'copy',
    'providerLabRouting': 'copy',
    'providerLabRoutingFavorites': 'copy',
    'provider_default_program': 'copy',
    'provider_facility': 'copy',
    'providerbillcenter': 'copy',
    'providersite': 'copy',
    'providerstudy': 'copy',
    'publicKeys': 'copy',
    'queue': 'copy',
    'queue_document_link': 'copy',
    'quickList': 'merge',
    'quickListUser': 'copy',
    'radetail': 'copy',
    'raheader': 'copy',
    'rbt_groups': 'copy',
    'recycle_bin': 'archive',
    'recyclebin': 'copy',
    'rehabStudy2004': 'copy',
    'relationships': 'copy',
    'remoteAttachments': 'copy',
    'report': 'copy',
    'reportByExamples': 'copy',
    'reportByExamplesFavorite': 'copy',
    'reportConfig': 'copy',
    'reportFilter': 'copy',
    'reportItem': 'copy',
    'reportTableFieldCaption': 'copy',
    'reportTemplates': 'copy',
    'report_date': 'copy',
    'report_date_sp': 'archive',
    'report_doctext': 'archive',
    'report_document': 'archive',
    'report_filter': 'archive',
    'report_letters': 'copy',
    'report_lk_reportgroup': 'archive',
    'report_option': 'archive',
    'report_qgviewfield': 'archive',
    'report_qgviewsummary': 'archive',
    'report_role': 'archive',
    'report_template': 'archive',
    'report_template_criteria': 'archive',
    'report_template_org': 'archive',
    'reportagesex': 'copy',
    'reportprovider': 'copy',
    'reporttemp': 'copy',
    'resident_oscarMsg': 'archive',
    'room': 'copy',
    'room_bed': 'archive',
    'room_bed_historical': 'archive',
    'room_demographic': 'archive',
    'room_type': 'archive',
    'rschedule': 'copy',
    'scheduledate': 'copy',
    'scheduleholiday': 'copy',
    'scheduletemplate': 'copy',
    'scheduletemplatecode': 'copy',
    'scratch_pad': 'copy',
    'secObjPrivilege': 'merge',
    'secObjectName': 'merge',
    'secPrivilege': 'reference',
    'secRole': 'copy',
    'secSite': 'archive',
    'secUserRole': 'copy',
    'security': 'copy',
    'serviceSpecialists': 'copy',
    'sharing_acl_definition': 'drop',
    'sharing_actor': 'drop',
    'sharing_affinity_domain': 'drop',
    'sharing_clinic_info': 'drop',
    'sharing_code_mapping': 'drop',
    'sharing_code_value': 'drop',
    'sharing_document_export': 'archive',
    'sharing_exported_doc': 'archive',
    'sharing_infrastructure': 'drop',
    'sharing_mapping_code': 'drop',
    'sharing_mapping_edoc': 'archive',
    'sharing_mapping_eform': 'archive',
    'sharing_mapping_misc': 'archive',
    'sharing_mapping_site': 'drop',
    'sharing_patient_document': 'archive',
    'sharing_patient_network': 'archive',
    'sharing_patient_policy_consent': 'archive',
    'sharing_policy_definition': 'drop',
    'sharing_value_set': 'drop',
    'site': 'copy',
    'site_role_mpg': 'archive',
    'specialistsJavascript': 'reference',
    'specialty': 'reference',
    'study': 'copy',
    'studydata': 'copy',
    'studylogin': 'copy',
    'survey': 'copy',
    'surveyData': 'copy',
    'survey_test_data': 'archive',
    'survey_test_instance': 'archive',
    'table_modification': 'copy',
    'tickler': 'copy',
    'tickler_category': 'merge',
    'tickler_comments': 'copy',
    'tickler_link': 'copy',
    'tickler_text_suggest': 'merge',
    'tickler_update': 'copy',
    'uploadfile_from': 'archive',
    'user_ds_message_prefs': 'copy',
    'vacancy': 'copy',
    'vacancy_client_match': 'copy',
    'vacancy_template': 'copy',
    'validations': 'merge',
    'view': 'copy',
    'waitingList': 'copy',
    'waitingListName': 'copy',
    'workflow': 'copy',
}
B3_FLAGGED_COLUMNS = {
    'document': {
        'fileSignature':
            "`fileSignature` IS NOT NULL AND `fileSignature` <> ''",
    },
    'drugs': {
        'dispensingUnits':
            "`dispensingUnits` IS NOT NULL AND `dispensingUnits` <> ''",
    },
    'favorites': {
        'dispensingUnits':
            "`dispensingUnits` IS NOT NULL AND `dispensingUnits` <> ''",
    },
}
CHARSET_SCAN = {
    'appointment': ['reason', 'notes', 'name'],
    'casemgmt_note': ['note'],
    'consultationRequests': ['reason', 'clinicalInfo'],
    'consultationRequestsArchive': ['reason', 'clinicalInfo'],
    'demographic': ['last_name', 'first_name', 'address', 'city'],
    'demographiccust': ['content'],
    'document': ['docdesc'],
    'drugs': ['special', 'comment'],
    'messagetbl': ['thesubject', 'themessage'],
    'tickler': ['message'],
}
DROPPED_PROP_PREFIXES = [
    'ldap.',
    'OLIS_',
    'olis_',
    'util.erx.',
    'born',
    'INTEGRATOR_',
    'MY_OSCAR',
    'MYOSCAR',
    'myoscar',
    'myOSCAR',
    'oscar_myoscar',
    'mymeds',
    'MYDRUGREF',
    'CBI_',
    'clinicaid',
    'indivica',
    'spire_',
    'redirectstudysite_',
    'sharingcenter',
    'cr_security',
    'RX3',
    'loginlogo',
    'logintext',
    'logintitle',
    'eaaps.',
    'streethealth',
    'hsfo',
    'osp.',
    'vendor',
    'software',
]
DROPPED_PROP_KEYS = [
    'ALT_DISCHARGE_REASON',
    'AdtA09Handler.CHECK_IN_EARLY_ALLOWANCE',
    'AdtA09Handler.CHECK_IN_LATE_ALLOWANCE',
    'CASELOAD_DEFAULT_ALL_PROVIDERS',
    'DOCUMENT_DOWNLOAD_METHOD',
    'DOC_FORWARD',
    'EA_FORWORD',
    'HELP_SEARCH_URL',
    'HL7_A04_TRANSPORT_ADDR',
    'HL7_A04_TRANSPORT_PORT',
    'NEW_BC_TELEPLAN',
    'OMD_HRM_AUTH_KEY_FILENAME',
    'OMD_HRM_IP',
    'OMD_HRM_PORT',
    'OMD_HRM_REMOTE_DIR',
    'OMD_HRM_USER',
    'ORN_PILOT',
    'RA_FORWORD',
    'TA_FORWARD',
    'TESTING',
    'TRANSPORTATION_TIME_MANDATORY',
    'USE_CAISI_LOGO',
    'USE_NEW_ECHART',
    'VMSTAT_LOGGING_PERIOD',
    'admin.hph',
    'appt_intake_form',
    'casemgmt.note.password.enabled',
    'ckd_notification_scheme',
    'clientdropbox',
    'cobalt',
    'contact.required.program',
    'documentUploader.maxNumberOfFiles',
    'enable_create_child_record',
    'enable_rx_custom_methodone_suboxone',
    'enable_wait_list_email_notifications',
    'faxIdentifier',
    'faxKeystore',
    'faxLogo',
    'faxURI',
    'groupModuleEnabled',
    'hl7_a04_fail_dir',
    'l7_a04_sent_dir',
    'labreq_CKD',
    'ontariomd_cds_diabetes_link',
    'oscarMeasurement_css',
    'oscarMeasurement_css_download_method',
    'professionalContact.required.program',
    'professionalContact.required.workPhone',
    'rx.enable_internal_dispensing',
    'schedule.groupsFromPrograms',
    'wait_list_email_notification_period',
    'wait_list_email_notification_program_ids',
]
STOCK_ROLE_NAMES = [
    'CAISI ADMIN',
    'Case Manager',
    'Client Service Worker',
    'Clinical Assistant',
    'Clinical Case Manager',
    'Clinical Social Worker',
    'Counselling Intern',
    'Field Note Admin',
    'HRMAdmin',
    'Housing Worker',
    'Medical Secretary',
    'Nurse Manager',
    'Partner Doctor',
    'RN',
    'RPN',
    'Recreation Therapist',
    'Site Manager',
    'Support Counsellor',
    'Support Worker',
    'Vaccine Provider',
    'admin',
    'counsellor',
    'doctor',
    'er_clerk',
    'external',
    'locum',
    'moderator',
    'nurse',
    'property staff',
    'psychiatrist',
    'receptionist',
    'secretary',
    'student',
]
LEGACY_PREVENTION_TYPES = [
    'CHOLERA',
    'CTC',
    'DTaP-HBV-IPV-Hib',
    'Dukoral',
    'Flu',
    'H1N1',
    'HPV Vaccine',
    'HZV',
    'HepA',
    'HepA+B',
    'HepAB',
    'HepB',
    'Influenza',
    'MMRV',
    'Measles',
    'Men-B',
    'MenC-C',
    'Pneu',
    'Pneu-C-7',
    'Pneumococcus',
    'Pneumovax',
    'Poliovirus',
    'Rabies',
    'Rot',
    'Rotavirus',
    'TdP',
    'TdP-IPV',
    'Tetanus',
    'Typh',
    'Typhoid',
    'Typhoid-I',
    'VZ',
    'Varicella',
    'Zos',
    'Zostavax',
    'dTaP',
    'dTap',
    'fIPV',
]
APPOINTMENT_STATUS_RULES = {
    'columns': [
        'status',
        'description',
        'color',
        'icon',
        'active',
        'short_letter_colour',
        'short_letters',
    ],
    'stock': [
        ['B', 'Billed', '#3ea4e1', 'billed.gif', 1, 0, 'BILL'],
        ['B', 'Billed', '#3ea4e1', 'billed.gif', 1, None, None],
        ['C', 'Cancelled', '#999999', 'cancel.gif', 1, 0, 'CAN'],
        ['C', 'Cancelled', '#999999', 'cancel.gif', 1, None, None],
        ['E', 'Empty Room', '#FFFF33', 'empty.gif', 1, 0, 'EmpRm'],
        ['E', 'Empty Room', '#FFFF33', 'empty.gif', 1, None, None],
        ['H', 'Here', '#00ee00', 'here.gif', 1, 0, 'HERE'],
        ['H', 'Here', '#00ee00', 'here.gif', 1, None, None],
        ['N', 'No Show', '#cccccc', 'noshow.gif', 1, 0, 'NOSHO'],
        ['N', 'No Show', '#cccccc', 'noshow.gif', 1, None, None],
        ['P', 'Picked', '#FFBBFF', 'picked.gif', 1, 0, 'PICK'],
        ['P', 'Picked', '#FFBBFF', 'picked.gif', 1, None, None],
        ['T', 'Daysheet Printed', '#FDFEC7', 'todo.gif', 1, 0, 'DSPrt'],
        ['T', 'Daysheet Printed', '#FDFEC7', 'todo.gif', 1, None, None],
        ['a', 'Customized 1', '#897DF8', '1.gif', 1, 0, 'CUST1'],
        ['a', 'Customized 1', '#897DF8', '1.gif', 1, None, None],
        ['b', 'Customized 2', '#897DF8', '2.gif', 1, 0, 'CUST2'],
        ['b', 'Customized 2', '#897DF8', '2.gif', 1, None, None],
        ['c', 'Customized 3', '#897DF8', '3.gif', 0, 0, 'CUST3'],
        ['c', 'Customized 3', '#897DF8', '3.gif', 0, None, None],
        ['d', 'Customized 4', '#897DF8', '4.gif', 1, 0, 'CUST4'],
        ['d', 'Customized 4', '#897DF8', '4.gif', 1, None, None],
        ['e', 'Customized 5', '#897DF8', '5.gif', 1, 0, 'CUST5'],
        ['e', 'Customized 5', '#897DF8', '5.gif', 1, None, None],
        ['f', 'Custumized 6', '#897DF8', '6.gif', 0, None, None],
        ['t', 'To Do', '#FDFEC7', 'starbill.gif', 1, 0, 'TODO'],
        ['t', 'To Do', '#FDFEC7', 'starbill.gif', 1, None, None],
    ],
    'carlos': [
        'B',
        'C',
        'E',
        'H',
        'N',
        'P',
        'T',
        'a',
        'b',
        'c',
        'd',
        'e',
        'f',
        'h',
        't',
    ],
    'carlos_added': ['f', 'h'],
}
PROFILE_BC = {
    'SCHEMA_MAP_VERSION': 'o19map-14+cade3be4',
    'O19_PROFILE': 'bc',
    'PATIENT_DATA_TABLES': [
        'DrugDispensing',
        'DrugDispensingMapping',
        'Eyeform',
        'EyeformConsultationReport',
        'EyeformFollowUp',
        'EyeformOcularProcedure',
        'EyeformSpecsHistory',
        'EyeformTestBook',
        'IntegratorConsent',
        'IntegratorConsentComplexExitInterview',
        'IntegratorConsentShareDataMap',
        'OcanClientForm',
        'OcanClientFormData',
        'OcanStaffForm',
        'OcanStaffFormData',
        'OcanSubmissionLog',
        'PHRVerification',
        'batch_billing',
        'bed_demographic',
        'bed_demographic_historical',
        'bed_demographic_status',
        'complaint',
        'demographicSite',
        'formAR',
        'formAdf',
        'formIntakeHx',
        'formLabReq07',
        'formLabReq10',
        'formONAREnhanced',
        'formONAREnhancedRecord',
        'formONAREnhancedRecordExt1',
        'formONAREnhancedRecordExt2',
        'formPositionHazard',
        'formType2Diabetes',
        'form_hsfo_visit',
        'formfollowup',
        'functionalCentreAdmission',
        'group_note_link',
        'hsfo_patient',
        'incident',
        'indivoDocs',
        'intake',
        'intake_answer',
        'intake_answer_element',
        'oncall_questionnaire',
        'oscar_annotations',
        'phr_actions',
        'phr_document_ext',
        'phr_documents',
        'preventionsBilling',
        'resident_oscarMsg',
        'room_demographic',
        'sharing_document_export',
        'sharing_exported_doc',
        'sharing_mapping_edoc',
        'sharing_mapping_eform',
        'sharing_mapping_misc',
        'sharing_patient_document',
        'sharing_patient_network',
        'sharing_patient_policy_consent',
    ],
    'KNOWN_TABLES': {
        'AppDefinition': 'copy',
        'AppUser': 'copy',
        'AppointmentSearch': 'copy',
        'BORNPathwayMapping': 'drop',
        'BornTransmissionLog': 'archive',
        'CVCImmunization': 'copy',
        'CVCMapping': 'copy',
        'CVCMedication': 'copy',
        'CVCMedicationGTIN': 'copy',
        'CVCMedicationLotNumber': 'copy',
        'CdsClientForm': 'copy',
        'CdsClientFormData': 'copy',
        'CdsFormOption': 'reference',
        'CdsHospitalisationDays': 'copy',
        'ClientLink': 'copy',
        'Consent': 'copy',
        'Contact': 'copy',
        'ContactSpecialty': 'reference',
        'ContactType': 'archive',
        'CtlRelationships': 'reference',
        'DHIRSubmissionLog': 'copy',
        'DemographicContact': 'copy',
        'Department': 'copy',
        'DigitalSignature': 'copy',
        'DocumentExtraReviewer': 'copy',
        'DrugDispensing': 'archive',
        'DrugDispensingMapping': 'archive',
        'DrugProduct': 'copy',
        'DrugProductTemplate': 'archive',
        'EFormDocs': 'copy',
        'EFormReportTool': 'copy',
        'EncounterType': 'archive',
        'Episode': 'copy',
        'Eyeform': 'archive',
        'EyeformConsultationReport': 'archive',
        'EyeformFollowUp': 'archive',
        'EyeformMacro': 'archive',
        'EyeformOcularProcedure': 'archive',
        'EyeformProcedureBook': 'archive',
        'EyeformSpecsHistory': 'archive',
        'EyeformTestBook': 'archive',
        'Facility': 'copy',
        'FaxClientLog': 'copy',
        'FlowSheetUserCreated': 'copy',
        'Flowsheet': 'copy',
        'FunctionalCentre': 'copy',
        'GroupNoteLink': 'copy',
        'HL7HandlerMSHMapping': 'merge',
        'HRMCategory': 'merge',
        'HRMDocument': 'copy',
        'HRMDocumentComment': 'copy',
        'HRMDocumentSubClass': 'copy',
        'HRMDocumentToDemographic': 'copy',
        'HRMDocumentToProvider': 'copy',
        'HRMProviderConfidentialityStatement': 'copy',
        'HRMSubClass': 'copy',
        'HnrDataValidation': 'copy',
        'ISO36612': 'copy',
        'Icd9Synonym': 'merge',
        'Institution': 'copy',
        'InstitutionDepartment': 'copy',
        'IntegratorConsent': 'archive',
        'IntegratorConsentComplexExitInterview': 'archive',
        'IntegratorConsentShareDataMap': 'archive',
        'IntegratorControl': 'drop',
        'IntegratorProgress': 'drop',
        'IntegratorProgressItem': 'drop',
        'IssueGroup': 'copy',
        'IssueGroupIssues': 'copy',
        'LookupList': 'merge',
        'LookupListItem': 'merge',
        'MyGroupAccessRestriction': 'copy',
        'MyGroupProgram': 'archive',
        'ORNCkdScreeningReportLog': 'archive',
        'ORNPreImplementationReportLog': 'archive',
        'OcanClientForm': 'archive',
        'OcanClientFormData': 'archive',
        'OcanConnexOption': 'archive',
        'OcanFormOption': 'archive',
        'OcanStaffForm': 'archive',
        'OcanStaffFormData': 'archive',
        'OcanSubmissionLog': 'archive',
        'OscarCode': 'merge',
        'OscarJob': 'reference',
        'OscarJobType': 'reference',
        'PHRVerification': 'archive',
        'PageMonitor': 'copy',
        'PreventionReport': 'copy',
        'PreventionsLotNrs': 'copy',
        'PrintResourceLog': 'copy',
        'ProductLocation': 'archive',
        'ProgramContactType': 'archive',
        'ProgramEncounterType': 'archive',
        'ProviderPreference': 'copy',
        'ProviderPreferenceAppointmentScreenEForm': 'copy',
        'ProviderPreferenceAppointmentScreenForm': 'copy',
        'ProviderPreferenceAppointmentScreenQuickLink': 'copy',
        'RemoteDataLog': 'copy',
        'RemoteIntegratedDataCopy': 'drop',
        'RemoteReferral': 'copy',
        'ResourceStorage': 'copy',
        'SecurityArchive': 'copy',
        'SecurityToken': 'archive',
        'SentToPHRTracking': 'archive',
        'ServiceAccessToken': 'copy',
        'ServiceClient': 'copy',
        'ServiceRequestToken': 'archive',
        'SystemMessage': 'copy',
        'access_type': 'copy',
        'admission': 'copy',
        'agency': 'copy',
        'allergies': 'copy',
        'app_lookuptable': 'merge',
        'app_lookuptable_fields': 'merge',
        'app_module': 'archive',
        'appointment': 'copy',
        'appointmentArchive': 'copy',
        'appointmentType': 'copy',
        'appointment_status': 'merge',
        'batchEligibility': 'reference',
        'batch_billing': 'archive',
        'bed': 'copy',
        'bed_check_time': 'archive',
        'bed_demographic': 'archive',
        'bed_demographic_historical': 'archive',
        'bed_demographic_status': 'archive',
        'bed_type': 'copy',
        'bill_recipients': 'copy',
        'billactivity': 'copy',
        'billcenter': 'merge',
        'billing': 'copy',
        'billing_cdm_service_codes': 'copy',
        'billing_history': 'copy',
        'billing_msp_servicecode_times': 'copy',
        'billing_on_3rdPartyAddress': 'copy',
        'billing_on_item_payment': 'copy',
        'billing_on_payment': 'copy',
        'billing_on_premium': 'archive',
        'billing_on_transaction': 'copy',
        'billing_payment_type': 'merge',
        'billing_preferences': 'copy',
        'billing_private_transactions': 'copy',
        'billing_service_code_conditions': 'copy',
        'billing_trayfees': 'copy',
        'billingdetail': 'copy',
        'billinginr': 'copy',
        'billinglocation': 'reference',
        'billingmaster': 'copy',
        'billingnote': 'copy',
        'billingperclimit': 'copy',
        'billingreferral': 'copy',
        'billingservice': 'merge',
        'billingstatus_types': 'copy',
        'billingtypes': 'copy',
        'billingvisit': 'merge',
        'caisi_form': 'copy',
        'caisi_form_data': 'copy',
        'caisi_form_data_tmpsave': 'copy',
        'caisi_form_instance': 'copy',
        'caisi_form_instance_tmpsave': 'drop',
        'caisi_form_question': 'archive',
        'caisi_role': 'copy',
        'casemgmt_cpp': 'copy',
        'casemgmt_issue': 'copy',
        'casemgmt_issue_notes': 'copy',
        'casemgmt_note': 'copy',
        'casemgmt_note_ext': 'copy',
        'casemgmt_note_link': 'copy',
        'casemgmt_note_lock': 'copy',
        'casemgmt_tmpsave': 'copy',
        'client_image': 'copy',
        'client_referral': 'copy',
        'clinic': 'copy',
        'clinic_location': 'copy',
        'clinic_nbr': 'copy',
        'complaint': 'archive',
        'config_Immunization': 'reference',
        'consentType': 'merge',
        'consultResponseDoc': 'copy',
        'consultationRequestExt': 'copy',
        'consultationRequestExtArchive': 'copy',
        'consultationRequests': 'copy',
        'consultationRequestsArchive': 'copy',
        'consultationResponse': 'copy',
        'consultationServices': 'merge',
        'consultdocs': 'copy',
        'country_codes': 'reference',
        'cr_cert': 'drop',
        'cr_iprange': 'drop',
        'cr_machine': 'drop',
        'cr_policy': 'drop',
        'cr_securityquestion': 'drop',
        'cr_user': 'drop',
        'cr_userrole': 'drop',
        'criteria': 'copy',
        'criteria_selection_option': 'copy',
        'criteria_type': 'merge',
        'criteria_type_option': 'merge',
        'cssStyles': 'copy',
        'ctl_billingservice': 'merge',
        'ctl_billingservice_age_rules': 'copy',
        'ctl_billingservice_premium': 'merge',
        'ctl_billingservice_sex_rules': 'copy',
        'ctl_billingtype': 'archive',
        'ctl_diagcode': 'merge',
        'ctl_doc_class': 'merge',
        'ctl_doctype': 'merge',
        'ctl_document': 'copy',
        'ctl_frequency': 'merge',
        'ctl_servicecodes_dxcodes': 'copy',
        'ctl_specialinstructions': 'merge',
        'custom_filter': 'copy',
        'custom_filter_assignees': 'copy',
        'custom_filter_providers': 'copy',
        'dashboard': 'copy',
        'dataExport': 'copy',
        'default_issue': 'copy',
        'default_role_access': 'copy',
        'demographic': 'copy',
        'demographicArchive': 'copy',
        'demographicExt': 'copy',
        'demographicExtArchive': 'copy',
        'demographicPharmacy': 'copy',
        'demographicQueryFavourites': 'copy',
        'demographicSets': 'copy',
        'demographicSite': 'archive',
        'demographic_merged': 'copy',
        'demographicaccessory': 'copy',
        'demographiccust': 'copy',
        'demographiccustArchive': 'copy',
        'demographicstudy': 'copy',
        'desannualreviewplan': 'copy',
        'desaprisk': 'copy',
        'diagnosticcode': 'reference',
        'diseases': 'copy',
        'doc_category': 'archive',
        'doc_manager': 'archive',
        'document': 'copy',
        'documentDescriptionTemplate': 'reference',
        'document_storage': 'copy',
        'drugReason': 'copy',
        'drugs': 'copy',
        'dsGuidelineProviderMap': 'copy',
        'dsGuidelines': 'copy',
        'dx_associations': 'copy',
        'dxresearch': 'copy',
        'eChart': 'copy',
        'eform': 'copy',
        'eform_data': 'copy',
        'eform_groups': 'copy',
        'eform_values': 'copy',
        'encounter': 'copy',
        'encounterForm': 'merge',
        'encounterWindow': 'copy',
        'encountertemplate': 'merge',
        'erefer_attachment': 'copy',
        'erefer_attachment_data': 'copy',
        'eyeform_macro_billing': 'archive',
        'eyeform_macro_def': 'archive',
        'facility_message': 'copy',
        'favorites': 'copy',
        'favoritesprivilege': 'copy',
        'fax_config': 'reference',
        'faxes': 'copy',
        'fileUploadCheck': 'copy',
        'flowsheet_customization': 'copy',
        'flowsheet_drug': 'copy',
        'flowsheet_dx': 'copy',
        'form': 'copy',
        'form2MinWalk': 'copy',
        'formAR': 'archive',
        'formAdf': 'archive',
        'formAdfV2': 'copy',
        'formAlpha': 'copy',
        'formAnnual': 'copy',
        'formAnnualV2': 'copy',
        'formBCAR': 'copy',
        'formBCAR2007': 'copy',
        'formBCAR2012': 'copy',
        'formBCAR2020': 'copy',
        'formBCAR2020Data': 'copy',
        'formBCAR2020Text': 'copy',
        'formBCBirthSumMo': 'copy',
        'formBCBirthSumMo2008': 'copy',
        'formBCClientChartChecklist': 'copy',
        'formBCHP': 'copy',
        'formBCINR': 'copy',
        'formBCNewBorn': 'copy',
        'formBCNewBorn2008': 'copy',
        'formBPMH': 'copy',
        'formCESD': 'copy',
        'formCaregiver': 'copy',
        'formConsult': 'copy',
        'formCostQuestionnaire': 'copy',
        'formCounseling': 'copy',
        'formDischargeSummary': 'copy',
        'formFalls': 'copy',
        'formGripStrength': 'copy',
        'formGrowth0_36': 'copy',
        'formGrowthChart': 'copy',
        'formHomeFalls': 'copy',
        'formImmunAllergy': 'copy',
        'formIntakeHx': 'archive',
        'formIntakeInfo': 'copy',
        'formInternetAccess': 'copy',
        'formInvoice': 'copy',
        'formLabReq': 'copy',
        'formLabReq07': 'archive',
        'formLabReq10': 'archive',
        'formLateLifeFDIDisability': 'copy',
        'formLateLifeFDIFunction': 'copy',
        'formMMSE': 'copy',
        'formMentalHealth': 'copy',
        'formMentalHealthForm1': 'copy',
        'formMentalHealthForm14': 'copy',
        'formMentalHealthForm42': 'copy',
        'formNoShowPolicy': 'copy',
        'formONAREnhanced': 'archive',
        'formONAREnhancedRecord': 'archive',
        'formONAREnhancedRecordExt1': 'archive',
        'formONAREnhancedRecordExt2': 'archive',
        'formPalliativeCare': 'copy',
        'formPeriMenopausal': 'copy',
        'formPositionHazard': 'archive',
        'formRhImmuneGlobulin': 'copy',
        'formRourke': 'copy',
        'formRourke2006': 'copy',
        'formRourke2009': 'copy',
        'formRourke2017': 'copy',
        'formSF36': 'copy',
        'formSF36Caregiver': 'copy',
        'formSatisfactionScale': 'copy',
        'formSelfAdministered': 'copy',
        'formSelfAssessment': 'copy',
        'formSelfEfficacy': 'copy',
        'formSelfManagement': 'copy',
        'formTreatmentPref': 'copy',
        'formType2Diabetes': 'archive',
        'formVTForm': 'copy',
        'formWCB': 'copy',
        'form_boolean_value': 'copy',
        'form_hsfo2_visit': 'copy',
        'form_hsfo_visit': 'archive',
        'formchf': 'copy',
        'formfollowup': 'archive',
        'formreceptionassessment': 'copy',
        'frm_labreq_preset': 'archive',
        'functionalCentreAdmission': 'archive',
        'functional_user_type': 'copy',
        'groupMembers_tbl': 'copy',
        'group_note_link': 'archive',
        'groups_tbl': 'copy',
        'gstControl': 'reference',
        'hash_audit': 'copy',
        'health_safety': 'copy',
        'hl7TextInfo': 'copy',
        'hl7TextMessage': 'copy',
        'hl7_link': 'copy',
        'hl7_message': 'copy',
        'hl7_msh': 'copy',
        'hl7_obr': 'copy',
        'hl7_obx': 'copy',
        'hl7_orc': 'copy',
        'hl7_pid': 'copy',
        'hsfo2_patient': 'copy',
        'hsfo2_system': 'copy',
        'hsfo_patient': 'archive',
        'hsfo_recommit_schedule': 'copy',
        'hsfo_system': 'archive',
        'icd10': 'merge',
        'icd9': 'merge',
        'ichppccode': 'merge',
        'immunizations': 'copy',
        'incident': 'archive',
        'incomingLabRules': 'copy',
        'indicatorTemplate': 'copy',
        'indivoDocs': 'archive',
        'intake': 'archive',
        'intake_answer': 'archive',
        'intake_answer_element': 'archive',
        'intake_answer_validation': 'archive',
        'intake_node': 'archive',
        'intake_node_js': 'archive',
        'intake_node_label': 'archive',
        'intake_node_template': 'archive',
        'intake_node_type': 'archive',
        'issue': 'copy',
        'joint_admissions': 'copy',
        'labPatientPhysicianInfo': 'copy',
        'labRequestReportLink': 'copy',
        'labTestResults': 'copy',
        'log': 'copy',
        'log_letters': 'copy',
        'log_teleplantx': 'copy',
        'lst_aboriginal': 'archive',
        'lst_actions_content': 'archive',
        'lst_admission_status': 'copy',
        'lst_bed_type': 'archive',
        'lst_casestatus': 'archive',
        'lst_complaint_method': 'archive',
        'lst_complaint_outcome': 'archive',
        'lst_complaint_section': 'archive',
        'lst_complaint_source': 'archive',
        'lst_complaint_subsection': 'archive',
        'lst_componentofservice': 'archive',
        'lst_country': 'archive',
        'lst_cursleeparrangement': 'archive',
        'lst_discharge_reason': 'copy',
        'lst_documentcategory': 'archive',
        'lst_documenttype': 'archive',
        'lst_encounter_type': 'archive',
        'lst_family_relationship': 'archive',
        'lst_field_category': 'copy',
        'lst_fieldtype': 'archive',
        'lst_gender': 'merge',
        'lst_incident_clientissues': 'archive',
        'lst_incident_disposition': 'archive',
        'lst_incident_nature': 'archive',
        'lst_incident_others': 'archive',
        'lst_intake_reject_reason': 'archive',
        'lst_language': 'archive',
        'lst_lengthofhomeless': 'archive',
        'lst_livedbefore': 'archive',
        'lst_message_type': 'archive',
        'lst_operator': 'archive',
        'lst_organization': 'copy',
        'lst_orgcd': 'copy',
        'lst_program_type': 'copy',
        'lst_province': 'archive',
        'lst_reason_notsign': 'archive',
        'lst_reasonforhomeless': 'archive',
        'lst_reasonforservice': 'archive',
        'lst_reasonnoadmit': 'archive',
        'lst_referredby': 'archive',
        'lst_referredto': 'archive',
        'lst_room_type': 'archive',
        'lst_sector': 'copy',
        'lst_service_restriction': 'copy',
        'lst_shelter': 'archive',
        'lst_shelter_standards': 'archive',
        'lst_sourceincome': 'archive',
        'lst_statusincanada': 'archive',
        'lst_title': 'archive',
        'lst_transportation_type': 'archive',
        'mdsMSH': 'copy',
        'mdsNTE': 'copy',
        'mdsOBR': 'copy',
        'mdsOBX': 'copy',
        'mdsPID': 'copy',
        'mdsPV1': 'copy',
        'mdsZCL': 'drop',
        'mdsZCT': 'drop',
        'mdsZFR': 'copy',
        'mdsZLB': 'copy',
        'mdsZMC': 'copy',
        'mdsZMN': 'copy',
        'mdsZRG': 'copy',
        'measurementCSSLocation': 'copy',
        'measurementGroup': 'merge',
        'measurementGroupStyle': 'merge',
        'measurementMap': 'merge',
        'measurementType': 'merge',
        'measurementTypeDeleted': 'copy',
        'measurements': 'copy',
        'measurementsDeleted': 'copy',
        'measurementsExt': 'copy',
        'messagelisttbl': 'copy',
        'messagetbl': 'copy',
        'msgDemoMap': 'copy',
        'mygroup': 'copy',
        'onCallClinicDates': 'archive',
        'oncall_questionnaire': 'archive',
        'oscarKeys': 'copy',
        'oscar_annotations': 'archive',
        'oscar_msg_type': 'reference',
        'oscarcommlocations': 'reference',
        'other_id': 'copy',
        'partial_date': 'copy',
        'patientLabRouting': 'copy',
        'pharmacyInfo': 'copy',
        'phr_actions': 'archive',
        'phr_document_ext': 'archive',
        'phr_documents': 'archive',
        'pmm_log': 'copy',
        'prescribe': 'copy',
        'prescription': 'copy',
        'preventions': 'copy',
        'preventionsBilling': 'archive',
        'preventionsExt': 'copy',
        'professionalSpecialists': 'copy',
        'program': 'copy',
        'programSignature': 'copy',
        'program_access': 'copy',
        'program_access_roles': 'copy',
        'program_client_restriction': 'copy',
        'program_clientstatus': 'copy',
        'program_functional_user': 'copy',
        'program_provider': 'copy',
        'program_provider_team': 'copy',
        'program_queue': 'copy',
        'program_team': 'copy',
        'property': 'merge',
        'provider': 'copy',
        'providerArchive': 'copy',
        'providerExt': 'copy',
        'providerLabRouting': 'copy',
        'providerLabRoutingFavorites': 'copy',
        'provider_default_program': 'copy',
        'provider_facility': 'copy',
        'providerbillcenter': 'copy',
        'providersite': 'copy',
        'providerstudy': 'copy',
        'publicKeys': 'copy',
        'queue': 'copy',
        'queue_document_link': 'copy',
        'quickList': 'merge',
        'quickListUser': 'copy',
        'radetail': 'copy',
        'raheader': 'copy',
        'rbt_groups': 'copy',
        'recycle_bin': 'archive',
        'recyclebin': 'copy',
        'rehabStudy2004': 'copy',
        'relationships': 'copy',
        'remoteAttachments': 'copy',
        'report': 'copy',
        'reportByExamples': 'copy',
        'reportByExamplesFavorite': 'copy',
        'reportConfig': 'copy',
        'reportFilter': 'copy',
        'reportItem': 'copy',
        'reportTableFieldCaption': 'copy',
        'reportTemplates': 'copy',
        'report_date': 'copy',
        'report_date_sp': 'archive',
        'report_doctext': 'archive',
        'report_document': 'archive',
        'report_filter': 'archive',
        'report_letters': 'copy',
        'report_lk_reportgroup': 'archive',
        'report_option': 'archive',
        'report_qgviewfield': 'archive',
        'report_qgviewsummary': 'archive',
        'report_role': 'archive',
        'report_template': 'archive',
        'report_template_criteria': 'archive',
        'report_template_org': 'archive',
        'reportagesex': 'copy',
        'reportprovider': 'copy',
        'reporttemp': 'copy',
        'resident_oscarMsg': 'archive',
        'room': 'copy',
        'room_bed': 'archive',
        'room_bed_historical': 'archive',
        'room_demographic': 'archive',
        'room_type': 'archive',
        'rschedule': 'copy',
        'scheduledate': 'copy',
        'scheduleholiday': 'copy',
        'scheduletemplate': 'copy',
        'scheduletemplatecode': 'copy',
        'scratch_pad': 'copy',
        'secObjPrivilege': 'merge',
        'secObjectName': 'merge',
        'secPrivilege': 'reference',
        'secRole': 'copy',
        'secSite': 'archive',
        'secUserRole': 'copy',
        'security': 'copy',
        'serviceSpecialists': 'copy',
        'sharing_acl_definition': 'drop',
        'sharing_actor': 'drop',
        'sharing_affinity_domain': 'drop',
        'sharing_clinic_info': 'drop',
        'sharing_code_mapping': 'drop',
        'sharing_code_value': 'drop',
        'sharing_document_export': 'archive',
        'sharing_exported_doc': 'archive',
        'sharing_infrastructure': 'drop',
        'sharing_mapping_code': 'drop',
        'sharing_mapping_edoc': 'archive',
        'sharing_mapping_eform': 'archive',
        'sharing_mapping_misc': 'archive',
        'sharing_mapping_site': 'drop',
        'sharing_patient_document': 'archive',
        'sharing_patient_network': 'archive',
        'sharing_patient_policy_consent': 'archive',
        'sharing_policy_definition': 'drop',
        'sharing_value_set': 'drop',
        'site': 'copy',
        'site_role_mpg': 'archive',
        'specialistsJavascript': 'reference',
        'specialty': 'reference',
        'study': 'copy',
        'studydata': 'copy',
        'studylogin': 'copy',
        'survey': 'copy',
        'surveyData': 'copy',
        'survey_test_data': 'archive',
        'survey_test_instance': 'archive',
        'table_modification': 'copy',
        'teleplanC12': 'copy',
        'teleplanS00': 'copy',
        'teleplanS21': 'copy',
        'teleplanS22': 'copy',
        'teleplanS23': 'copy',
        'teleplanS25': 'copy',
        'teleplan_adj_codes': 'copy',
        'teleplan_refusal_code': 'copy',
        'teleplan_response_log': 'copy',
        'teleplan_submission_link': 'copy',
        'tickler': 'copy',
        'tickler_category': 'merge',
        'tickler_comments': 'copy',
        'tickler_link': 'copy',
        'tickler_text_suggest': 'merge',
        'tickler_update': 'copy',
        'uploadfile_from': 'archive',
        'user_ds_message_prefs': 'copy',
        'vacancy': 'copy',
        'vacancy_client_match': 'copy',
        'vacancy_template': 'copy',
        'validations': 'merge',
        'view': 'copy',
        'waitingList': 'copy',
        'waitingListName': 'copy',
        'wcb': 'copy',
        'wcb_bp_code': 'merge',
        'wcb_noi_code': 'merge',
        'wcb_side': 'merge',
        'workflow': 'copy',
    },
    'B3_FLAGGED_COLUMNS': {
        'document': {
            'fileSignature':
                "`fileSignature` IS NOT NULL AND `fileSignature` <> ''",
        },
        'drugs': {
            'dispensingUnits':
                "`dispensingUnits` IS NOT NULL AND `dispensingUnits` <> ''",
        },
        'favorites': {
            'dispensingUnits':
                "`dispensingUnits` IS NOT NULL AND `dispensingUnits` <> ''",
        },
    },
    'CHARSET_SCAN': {
        'appointment': ['reason', 'notes', 'name'],
        'casemgmt_note': ['note'],
        'consultationRequests': ['reason', 'clinicalInfo'],
        'consultationRequestsArchive': ['reason', 'clinicalInfo'],
        'demographic': ['last_name', 'first_name', 'address', 'city'],
        'demographiccust': ['content'],
        'document': ['docdesc'],
        'drugs': ['special', 'comment'],
        'messagetbl': ['thesubject', 'themessage'],
        'tickler': ['message'],
    },
    'STOCK_ROLE_NAMES': [
        'CAISI ADMIN',
        'Case Manager',
        'Client Service Worker',
        'Clinical Assistant',
        'Clinical Case Manager',
        'Clinical Social Worker',
        'Counselling Intern',
        'Field Note Admin',
        'HRMAdmin',
        'Housing Worker',
        'Medical Secretary',
        'Nurse Manager',
        'Partner Doctor',
        'RN',
        'RPN',
        'Recreation Therapist',
        'Site Manager',
        'Support Counsellor',
        'Support Worker',
        'Vaccine Provider',
        'admin',
        'counsellor',
        'doctor',
        'er_clerk',
        'external',
        'locum',
        'moderator',
        'nurse',
        'property staff',
        'psychiatrist',
        'receptionist',
        'secretary',
        'student',
    ],
}
PROFILES = {'bc': PROFILE_BC}
# === END GENERATED DATA ===

# === BEGIN GENERATED SCHEMA PATCHES (generate_manifests.py) ===
#: Dated OSCAR schema scripts and the tables (`table`) and columns
#: (`table.column`) each one left, lower-cased: (script, origin,
#: province, objects). origin 'oscar' is a script of the OSCAR 19
#: commit a7900d569d3f; 'later' is one only
#: the later lines CARLOS inherited carry (upstream `stable`,
#: Open-O), never credited with an object an OSCAR 19 install
#: creates itself. province is '' for every province. A script
#: that left nothing visible, or whose objects a later one removed,
#: is only counted (SCHEMA_PATCH_UNMARKED). Read by
#: check_source_fingerprint.
SCHEMA_PATCH_UNMARKED = 258
SCHEMA_PATCHES = (
    ('update-2006-12-05.sql', 'oscar', '', (
        'formrourke2006.p1_signature2w', 'formrourke2006.p1_signature1w',
        'formrourke2006.p1_signature1m', 'formrourke2006.p2_signature6m',
    )),
    ('update-2007-01-04.sql', 'oscar', '', ('formrhimmuneglobulin',)),
    ('update-2007-01-07.sql', 'oscar', '', ('reporttemplates',)),
    ('update-2007-01-17.sql', 'oscar', 'bc', (
        'formbcbirthsummo.pplos', 'formbcbirthsummo.admisdatetime',
        'formbcbirthsummo.dischargedatetime',
    )),
    ('update-2007-01-29.sql', 'oscar', '', (
        'rschedule.id', 'rschedule.status', 'scheduledate.id',
        'scheduledate.status',
    )),
    ('update-2007-04-13.sql', 'oscar', '', (
        'drugs.dosage', 'favorites.dosage', 'drugs.custom_instructions',
        'favorites.custom_instructions',
    )),
    ('update-2007-04-30.sql', 'oscar', '', ('reporttemplates.templatexml',)),
    ('update-2007-05-29.sql', 'oscar', 'on', (
        'billing_on_favourite.deleted',
    )),
    ('update-2007-06-11.sql', 'oscar', 'on', ('ctl_billingtype',)),
    ('update-2007-06-26.sql', 'oscar', 'bc', (
        'formbcnewborn.pg1_bloodrh', 'formbcnewborn.pg1_delromdonormilk',
    )),
    ('update-2007-07-13.sql', 'oscar', '', (
        'hl7textinfo', 'hl7textmessage', 'oscarkeys', 'publickeys',
    )),
    ('update-2007-07-17.sql', 'oscar', '', ('formconsult',)),
    ('update-2007-07-25.sql', 'oscar', '', ('gstcontrol',)),
    ('update-2007-08-01.sql', 'oscar', '', (
        'waitinglist.id', 'waitinglist.is_history', 'waitinglistname.group_no',
        'waitinglistname.provider_no', 'waitinglistname.create_date',
        'waitinglistname.is_history',
    )),
    ('update-2007-08-15.sql', 'oscar', '', ('issuegroup', 'issuegroupissues')),
    ('update-2007-08-16(2).sql', 'oscar', '', (
        'measurementsext', 'measurementmap', 'incominglabrules',
    )),
    ('update-2007-08-16.sql', 'oscar', 'on', ('formlabreq07',)),
    ('update-2007-09-18.sql', 'oscar', '', ('demographic_merged',)),
    ('update-2007-10-09.sql', 'oscar', '', (
        'hl7textmessage.fileuploadcheck_id',
    )),
    ('update-2007-10-16(2).sql', 'oscar', '', ('billingservice.gstflag',)),
    ('update-2007-10-16.sql', 'oscar', '', (
        'formconsult.t_name2', 'formconsult.consulttime',
    )),
    ('update-2007-10-23.sql', 'oscar', '', ('appointment.updatedatetime',)),
    ('update-2007-10-29.sql', 'oscar', '', (
        'demographic.alias', 'demographic.previousaddress',
        'demographic.children', 'demographic.sourceofincome',
        'demographic.citizenship', 'demographic.sin',
    )),
    ('update-2007-12-20.sql', 'oscar', '', ('hash_audit',)),
    ('update-2008-01-15(2).sql', 'oscar', '', ('study.current1',)),
    ('update-2008-01-15.sql', 'oscar', '', ('oscarcommlocations.current1',)),
    ('update-2008-01-16.sql', 'oscar', '', ('providerbillcenter',)),
    ('update-2008-01-28.sql', 'oscar', 'on', (
        'billing_on_cheader1.comment1', 'billing_on_cheader1.timestamp1',
    )),
    ('update-2008-01-29.sql', 'oscar', '', ('studylogin.current1',)),
    ('update-2008-01-30.sql', 'oscar', '', ('document.public1',)),
    ('update-2008-02-21.sql', 'oscar', 'bc', ('formbcar2007',)),
    ('update-2008-03-03.sql', 'oscar', '', ('provider_facility',)),
    ('update-2008-03-06.sql', 'oscar', '', ('tickler.program_id',)),
    ('update-2008-03-07.sql', 'oscar', '', ('document.program_id',)),
    ('update-2008-03-10.sql', 'oscar', '', ('relationships.facility_id',)),
    ('update-2008-03-13.sql', 'oscar', '', ('provider_facility.provider_no',)),
    ('update-2008-03-16.sql', 'oscar', '', ('formbchp',)),
    ('update-2008-03-19.sql', 'oscar', '', (
        'formgrowthchart.date_8', 'formgrowthchart.bmi_14',
        'formgrowthchart.bmi_21', 'formgrowthchart.bmi_28',
        'formgrowthchart.bmi_35', 'formgrowthchart.bmi_42',
    )),
    ('update-2008-03-24.sql', 'oscar', '', ('formchf',)),
    ('update-2008-03-31.sql', 'oscar', '', ('user_ds_message_prefs',)),
    ('update-2008-04-04.sql', 'oscar', '', ('hash_audit.pkid',)),
    ('update-2008-04-06.sql', 'oscar', 'bc', (
        'formbcar2007.ar2_epds1', 'formbcar2007.ar2_epds4',
        'formbcar2007.ar2_epds7', 'formbcar2007.ar2_epds10',
        'formbcar2007.ar2_tweakw', 'formbcar2007.ar2_tweakk',
    )),
    ('update-2008-04-07.sql', 'oscar', '', (
        'lst_orgcd', 'secrole.description', 'secuserrole',
        'secobjectname.description', 'secobjectname.orgapplicable',
    )),
    ('update-2008-04-22.sql', 'oscar', 'on', (
        'formlabreq07.fobt_nonccc', 'formlabreq07.fobt_ccc',
    )),
    ('update-2008-05-09.sql', 'oscar', '', (
        'demographic.country_of_origin', 'country_codes',
    )),
    ('update-2008-07-09.sql', 'oscar', '', (
        'drugs.unitname', 'favorites.unitname',
    )),
    ('update-2008-08-27.sql', 'oscar', '', ('demographic.newsletter',)),
    ('update-2008-08-28.sql', 'oscar', '', ('icd10',)),
    ('update-2008-09-03.sql', 'oscar', '', ('favoritesprivilege',)),
    ('update-2008-09-07.sql', 'oscar', '', ('provider.practitionerno',)),
    ('update-2008-11-27.sql', 'oscar', '', ('reporttemplates.type',)),
    ('update-2008-12-10.sql', 'oscar', '', ('oscar_annotations',)),
    ('update-2008-12-15.sql', 'oscar', '', (
        'demographic.title', 'drugs.long_term', 'drugs.past_med',
        'drugs.patient_compliance', 'drugs.last_refill_date',
        'favorites.drug_form',
    )),
    ('update-2008-12-16.sql', 'oscar', 'bc', ('formbcar2007.ar2_urinecstxt',)),
    ('update-2009-01-14.sql', 'oscar', 'on', (
        'formlabreq07.psa_total', 'formlabreq07.psa_free',
        'formlabreq07.psa_insured', 'formlabreq07.psa_uninsured',
    )),
    ('update-2009-01-22.sql', 'oscar', '', (
        'allergies.start_date', 'document.reviewer', 'document.reviewdatetime',
        'casemgmt_note_link', 'casemgmt_note_ext',
    )),
    ('update-2009-01-26.sql', 'oscar', 'on', (
        'formlabreq07.copy2clinician', 'formlabreq07.copylname',
        'formlabreq07.copyfname', 'formlabreq07.copyaddress',
    )),
    ('update-2009-02-19.sql', 'oscar', '', ('document.source',)),
    ('update-2009-02-20.sql', 'oscar', '', ('flowsheet_customization',)),
    ('update-2009-02-23.sql', 'oscar', '', (
        'demographic.official_lang', 'demographic.spoken_lang',
        'drugs.outside_provider_name', 'drugs.outside_provider_ohip',
        'drugs.written_date',
    )),
    ('update-2009-02-25.sql', 'oscar', '', ('allergies.regional_identifier',)),
    ('update-2009-02-28.sql', 'oscar', '', ('tickler_link',)),
    ('update-2009-03-02.sql', 'oscar', '', ('prescription.rx_comments',)),
    ('update-2009-03-05.sql', 'oscar', '', ('labrequestreportlink',)),
    ('update-2009-03-06.sql', 'oscar', '', ('flowsheet_drug',)),
    ('update-2009-03-10.sql', 'oscar', '', ('view',)),
    ('update-2009-03-13.sql', 'oscar', '', ('flowsheet_dx',)),
    ('update-2009-03-13b.sql', 'oscar', '', (
        'scheduletemplatecode.bookinglimit',
    )),
    ('update-2009-03-14.sql', 'oscar', '', ('document.responsible',)),
    ('update-2009-03-14b.sql', 'oscar', '', ('radetail.claim_no',)),
    ('update-2009-03-16.sql', 'oscar', '', ('demographicsets.archive',)),
    ('update-2009-03-19.sql', 'oscar', '', ('log.demographic_no',)),
    ('update-2009-06-06.sql', 'oscar', '', (
        'dsguidelines', 'dsguidelineprovidermap',
    )),
    ('update-2009-06-08.sql', 'oscar', '', (
        'billingperclimit.effective_date',
    )),
    ('update-2009-06-12.sql', 'oscar', '', (
        'billingservice.termination_date',
    )),
    ('update-2009-06-15.sql', 'oscar', '', ('log.data',)),
    ('update-2009-07-02.sql', 'oscar', '', (
        'provider.signed_confidentiality',
    )),
    ('update-2009-07-31.sql', 'oscar', 'bc', ('billingmaster.wcb_id',)),
    ('update-2009-08-20.sql', 'oscar', '', ('dx_associations',)),
    ('update-2009-08-20b.sql', 'oscar', '', ('dxresearch.association',)),
    ('update-2009-10-02.sql', 'oscar', '', ('site', 'providersite')),
    ('update-2009-10-22.sql', 'oscar', '', (
        'drugs.archived_reason', 'drugs.archived_date',
        'drugs.hide_from_drug_profile',
    )),
    ('update-2010-02-01.sql', 'oscar', '', ('drugs.special_instruction',)),
    ('update-2010-02-25.sql', 'oscar', '', ('demographic.anonymous',)),
    ('update-2010-03-26.sql', 'oscar', '', ('integratorcontrol',)),
    ('update-2010-03-30.sql', 'oscar', '', ('drugs.custom_note',)),
    ('update-2010-04-29.sql', 'oscar', '', (
        'eform.patient_independent', 'eform_data.patient_independent',
    )),
    ('update-2010-05-05.sql', 'oscar', '', ('document.number_of_pages',)),
    ('update-2010-05-21.sql', 'oscar', '', (
        'professionalspecialists.lastupdated',
    )),
    ('update-2010-06-02.sql', 'oscar', '', ('other_id',)),
    ('update-2010-06-04.sql', 'oscar', '', ('queue', 'queue_document_link')),
    ('update-2010-06-16.sql', 'oscar', '', (
        'publickeys.matchingprofessionalspecialistid',
    )),
    ('update-2010-06-21.sql', 'oscar', '', ('program.sitespecificfield',)),
    ('update-2010-06-25.sql', 'oscar', '', (
        'hl7textmessage.servicename', 'hl7textmessage.created',
        'professionalspecialists.edataurl',
        'professionalspecialists.edataoscarkey',
        'professionalspecialists.edataservicekey', 'publickeys.privatekey',
    )),
    ('update-2010-06-29-2.sql', 'oscar', '', (
        'gstcontrol.id', 'billingperclimit.id',
    )),
    ('update-2010-09-05.sql', 'oscar', '', ('providerpreference',)),
    ('update-2010-10-07.sql', 'oscar', '', (
        'demographic.lastupdateuser', 'demographic.lastupdatedate',
        'appointment.lastupdateuser', 'demographicarchive', 'providerarchive',
        'appointmentarchive',
    )),
    ('update-2010-10-20.sql', 'oscar', '', (
        'providerpreferenceappointmentscreenform',
        'providerpreferenceappointmentscreeneform',
    )),
    ('update-2010-11-04.sql', 'oscar', '', ('document.appointment_no',)),
    ('update-2010-11-06.sql', 'oscar', '', ('queue_document_link.status',)),
    ('update-2010-11-10-2.sql', 'oscar', '', ('eyeform',)),
    ('update-2010-11-12.1.sql', 'oscar', '', (
        'professionalspecialists.annotation',
        'consultationrequests.followupdate',
    )),
    ('update-2010-11-12.sql', 'oscar', '', (
        'demographic.roster_date', 'demographicarchive.roster_date',
    )),
    ('update-2010-11-30.sql', 'oscar', '', (
        'site.providerid_from', 'site.providerid_to',
        'consultationrequests.site_name',
    )),
    ('update-2010-12-01.sql', 'oscar', '', ('formrourke2009',)),
    ('update-2011-01-18.sql', 'oscar', '', ('consultationrequestext',)),
    ('update-2011-02-15.sql', 'oscar', '', ('casemgmt_note.appointmentno',)),
    ('update-2011-02-22.sql', 'oscar', '', ('measurements.appointmentno',)),
    ('update-2011-03-10.sql', 'oscar', '', ('eyeformconsultationreport',)),
    ('update-2011-03-15.sql', 'oscar', '', (
        'providerpreference.defaultdonotdeletebilling',
        'providerpreference.defaultdxcode',
    )),
    ('update-2011-03-22.sql', 'oscar', '', (
        'eyeformfollowup', 'eyeformprocedurebook', 'eyeformtestbook',
        'eyeformocularprocedure', 'eyeformspecshistory', 'eyeformmacro',
    )),
    ('update-2011-04-01.sql', 'oscar', '', ('demographiccontact', 'contact')),
    ('update-2011-04-11.1.sql', 'oscar', '', ('ctl_billingservice.id',)),
    ('update-2011-04-15.sql', 'oscar', '', (
        'providerpreferenceappointmentscreenquicklink',
        'providerpreference.appointmentscreenlinknamedisplaylength',
    )),
    ('update-2011-04-20.1.sql', 'oscar', '', ('scheduletemplatecode.id',)),
    ('update-2011-04-21.sql', 'oscar', '', (
        'appointment.urgency', 'appointmentarchive.urgency',
    )),
    ('update-2011-04-29.sql', 'oscar', '', ('drugs.non_authoritative',)),
    ('update-2011-05-09.sql', 'oscar', '', ('allergies.life_stage',)),
    ('update-2011-05-10.sql', 'oscar', '', ('drugs.pickup_datetime',)),
    ('update-2011-05-11.sql', 'oscar', '', (
        'pharmacyinfo.servicelocationidentifier',
    )),
    ('update-2011-05-16.sql', 'oscar', '', ('appointmenttype',)),
    ('update-2011-05-24.sql', 'oscar', '', ('drugreason',)),
    ('update-2011-05-26.sql', 'oscar', '', (
        'drugs.etreatmenttype', 'formrourke2009.p2_choking6mnotdiscussed',
        'formrourke2009.p3_liquids9mokconcerns',
        'formrourke2009.p3_corneal9mnotdiscussed',
        'formrourke2009.p4_points2wantnotdiscussed',
        'formrourke2009.p4_nippisingattained',
    )),
    ('update-2011-05-30.sql', 'oscar', '', (
        'facility.enableencountertime',
        'facility.enableencountertransportationtime',
        'casemgmt_note.hourofencountertime',
        'casemgmt_note.minuteofencountertime',
        'casemgmt_note.hourofenctransportationtime',
        'casemgmt_note.minuteofenctransportationtime',
    )),
    ('update-2011-06-13.sql', 'oscar', '', ('securitytoken',)),
    ('update-2011-06-17.sql', 'oscar', '', (
        'drugs.dispense_interval', 'drugs.refill_quantity',
        'drugs.refill_duration',
    )),
    ('update-2011-06-18.sql', 'oscar', '', (
        'hrmcategory', 'hrmdocument', 'hrmdocumentsubclass',
        'hrmdocumenttodemographic', 'hrmdocumenttoprovider', 'dataexport',
    )),
    ('update-2011-06-19.sql', 'oscar', '', (
        'demographic.patient_status_date',
        'demographicarchive.patient_status_date', 'drugs.rxstatus',
    )),
    ('update-2011-06-20.sql', 'oscar', '', (
        'drugs.hide_cpp', 'demographic.roster_termination_date',
        'demographicarchive.roster_termination_date',
    )),
    ('update-2011-06-21.sql', 'oscar', '', (
        'facility.rxinteractionwarninglevel',
    )),
    ('update-2011-06-25.sql', 'oscar', '', (
        'document_storage', 'demographicarchive.id',
    )),
    ('update-2011-06-26.1.sql', 'oscar', '', ('drugs.position',)),
    ('update-2011-06-27.sql', 'oscar', '', (
        'document.docclass', 'document.docsubclass', 'ctl_doc_class',
        'allergies.position',
    )),
    ('update-2011-06-29.1.sql', 'oscar', '', (
        'hrmdocumenttoprovider.viewed', 'hrmdocumentcomment',
        'hrmproviderconfidentialitystatement',
    )),
    ('update-2011-06-29.sql', 'oscar', '', ('casemgmt_note_link.other_id',)),
    ('update-2011-07-12.sql', 'oscar', '', ('flowsheetusercreated',)),
    ('update-2011-07-19.sql', 'oscar', '', (
        'hrmdocument.hrmcategoryid', 'hrmcategory.subclassnamemnemonic',
    )),
    ('update-2011-07-26.sql', 'oscar', '', ('issue.sortorderid',)),
    ('update-2011-07-27.sql', 'oscar', '', (
        'hrmdocument.sourcefacility', 'providerlabroutingfavorites',
    )),
    ('update-2011-08-03.sql', 'oscar', '', ('partial_date',)),
    ('update-2011-08-04.sql', 'oscar', 'on', (
        'olissystempreferences.filterpatients',
    )),
    ('update-2011-08-11.sql', 'oscar', '', ('demographic.myoscarusername',)),
    ('update-2011-08-16.sql', 'oscar', '', ('remotedatalog',)),
    ('update-2011-08-17.sql', 'oscar', '', (
        'demographicarchive.myoscarusername', 'flowsheet',
    )),
    ('update-2011-08-21.sql', 'oscar', '', (
        'drugs.comment', 'drugs.start_date_unknown',
    )),
    ('update-2011-09-28.sql', 'oscar', '', ('demographiccontact.note',)),
    ('update-2011-10-14.sql', 'oscar', '', (
        'demographic.roster_termination_reason',
        'demographicarchive.roster_termination_reason',
    )),
    ('update-2011-10-20.sql', 'oscar', 'on', ('formlabreq10',)),
    ('update-2011-10-21.sql', 'oscar', '', ('phrverification',)),
    ('update-2011-10-23.sql', 'oscar', '', ('document.sourcefacility',)),
    ('update-2011-10-24.sql', 'oscar', '', (
        'appointment.imported_status', 'appointmentarchive.imported_status',
    )),
    ('update-2011-11-30.sql', 'oscar', '', (
        'formrourke2009.p2_fallsokconcerns',
    )),
    ('update-2011-12-07.sql', 'oscar', '', ('senttophrtracking',)),
    ('update-2012-01-11.sql', 'oscar', '', ('prescription.lastupdatedate',)),
    ('update-2012-01-13.sql', 'oscar', '', ('drugs.lastupdatedate',)),
    ('update-2012-01-16.sql', 'oscar', '', (
        'allergies.lastupdatedate', 'allergies.providerno',
    )),
    ('update-2012-01-17.sql', 'oscar', '', ('preventions.lastupdatedate',)),
    ('update-2012-01-19.1.sql', 'oscar', '', (
        'measurementsdeleted.originalid',
    )),
    ('update-2012-01-19.sql', 'oscar', '', ('measurementtype.createdate',)),
    ('update-2012-02-07.sql', 'oscar', '', ('ocanstaffform.consent',)),
    ('update-2012-02-16.sql', 'oscar', '', (
        'doc_category', 'doc_manager', 'uploadfile_from',
    )),
    ('update-2012-02-23.sql', 'oscar', '', ('remotereferral',)),
    ('update-2012-02-28_on.sql', 'oscar', 'on', (
        'billactivity.id', 'billactivity.sentdate',
    )),
    ('update-2012-02-29.1.sql', 'oscar', '', (
        'demographicsets.id', 'demographicpharmacy.id', 'groupmembers_tbl.id',
    )),
    ('update-2012-02-29.2.sql', 'oscar', '', (
        'measurementgroup.id', 'messagelisttbl.id',
    )),
    ('update-2012-02-29.3.sql', 'oscar', '', (
        'providerarchive.id', 'quicklist.id', 'quicklistuser.id',
    )),
    ('update-2012-02-29.4.sql', 'oscar', '', (
        'recycle_bin.id', 'remoteattachments.id', 'reportagesex.id',
        'reportprovider.id',
    )),
    ('update-2012-02-29.5.sql', 'oscar', '', ('specialistsjavascript.id',)),
    ('update-2012-02-29.sql', 'oscar', '', (
        'clinic_location.id', 'ctl_billingservice_premium.id',
        'ctl_diagcode.id', 'ctl_doctype.id',
    )),
    ('update-2012-03-05.sql', 'oscar', '', (
        'hl7textinfo.filler_order_num', 'hl7textinfo.sending_facility',
        'hl7handlermshmapping',
    )),
    ('update-2012-03-06.1.sql', 'oscar', '', ('hl7textinfo.label',)),
    ('update-2012-03-06.sql', 'oscar', '', (
        'log.securityid', 'billingservice.sliflag', 'clinic_nbr',
    )),
    ('update-2012-03-08.sql', 'oscar', '', (
        'cssstyles', 'billingservice.displaystyle',
    )),
    ('update-2012-03-12.sql', 'oscar', '', ('appointmentarchive.id',)),
    ('update-2012-03-15.1.sql', 'oscar', '', ('remoteintegrateddatacopy',)),
    ('update-2012-03-15.sql', 'oscar', '', ('appointment.creatorsecurityid',)),
    ('update-2012-03-20.1.sql', 'oscar', '', (
        'program.enableencountertime',
        'program.enableencountertransportationtime',
    )),
    ('update-2012-03-20.sql', 'oscar', '', ('eyeformmacro.slicode',)),
    ('update-2012-03-21.sql', 'oscar', '', (
        'appointmentarchive.creatorsecurityid',
    )),
    ('update-2012-03-26.sql', 'oscar', 'on', ('batch_billing',)),
    ('update-2012-03-27.sql', 'oscar', '', (
        'appointment.bookingsource', 'appointmentarchive.bookingsource',
    )),
    ('update-2012-03-29.sql', 'oscar', '', (
        'consultationrequests.signature_img',
        'consultationrequests.letterheadname',
        'consultationrequests.letterheadaddress',
        'consultationrequests.letterheadphone',
        'consultationrequests.letterheadfax',
    )),
    ('update-2012-03-30.sql', 'oscar', '', (
        'demographiccontact.facilityid', 'demographiccontact.creator',
    )),
    ('update-2012-04-09.sql', 'oscar', '', ('billing.billingtype',)),
    ('update-2012-04-11.sql', 'oscar', '', (
        'program.emailnotificationaddressescsv',
        'program.lastreferralnotification',
    )),
    ('update-2012-04-16.sql', 'oscar', '', ('vacancy_template',)),
    ('update-2012-04-24.sql', 'oscar', '', (
        'criteria_type', 'criteria_type_option', 'criteria',
        'criteria_selection_option', 'vacancy',
    )),
    ('update-2012-04-29.sql', 'oscar', '', ('mygroupaccessrestriction',)),
    ('update-2012-05-06.sql', 'oscar', '', (
        'vacancy_template.wl_program_id',
    )),
    ('update-2012-05-07.1.sql', 'oscar', '', (
        'tickler_update.assignedto', 'tickler_update.servicedate',
        'tickler_update.priority',
    )),
    ('update-2012-05-07.sql', 'oscar', '', ('tickler_text_suggest',)),
    ('update-2012-05-08.sql', 'oscar', '', (
        'professionalspecialists.referralno',
    )),
    ('update-2012-05-09-bc_only.sql', 'oscar', 'bc', (
        'billingreferral.country',
    )),
    ('update-2012-05-09.sql', 'oscar', '', ('episode',)),
    ('update-2012-05-18.sql', 'oscar', '', ('billing_on_payment',)),
    ('update-2012-05-21.1.sql', 'oscar', '', ('formonarenhanced',)),
    ('update-2012-05-29.sql', 'oscar', '', (
        'vacancy.id', 'vacancy.templateid', 'vacancy.dateclosed',
        'vacancy.reasonclosed', 'vacancy.emailnotificationaddressescsv',
    )),
    ('update-2012-05-30-hsfo2.sql', 'oscar', '', (
        'form_hsfo2_visit', 'hsfo2_patient', 'hsfo2_system',
        'hsfo_recommit_schedule',
    )),
    ('update-2012-06-07.sql', 'oscar', '', ('pagemonitor',)),
    ('update-2012-06-08.sql', 'oscar', '', ('formonarenhanced.episodeid',)),
    ('update-2012-06-13.sql', 'oscar', '', (
        'formonarenhanced.pg1_labcustom1label',
        'formonarenhanced.pg1_labcustom2result',
        'formonarenhanced.pg1_labcustom4label',
        'formonarenhanced.ar2_labcustom1result',
        'formonarenhanced.ar2_labcustom3label',
        'formonarenhanced.ar2_labcustom4result',
    )),
    ('update-2012-06-14.sql', 'oscar', '', (
        'formonarenhanced.pg1_geneticd1', 'formonarenhanced.pg1_geneticd2',
        'episode.notes',
    )),
    ('update-2012-06-19.sql', 'oscar', '', (
        'formonarenhanced.pg1_year11', 'formonarenhanced.pg1_length11',
        'formonarenhanced.pg1_ass11', 'formonarenhanced.pg1_oh_gest12',
        'formonarenhanced.pg1_svb12', 'formonarenhanced.pg1_comments2ar1',
    )),
    ('update-2012-06-22.sql', 'oscar', '', ('borntransmissionlog',)),
    ('update-2012-06-23.sql', 'oscar', '', (
        'formonarenhanced.pg2_date55', 'formonarenhanced.pg2_gest58',
        'formonarenhanced.pg2_wt61', 'formonarenhanced.pg2_fhr64',
        'formonarenhanced.pg2_urinegl67', 'formonarenhanced.pg2_comments70',
    )),
    ('update-2012-06-26.sql', 'oscar', '', (
        'providerpreference.erxenabled', 'providerpreference.erx_sso_url',
        'providerpreference.erxusername', 'providerpreference.erxpassword',
        'providerpreference.erxfacility', 'providerpreference.erxtrainingmode',
    )),
    ('update-2012-06-29.sql', 'oscar', '', (
        'vacancy.wlprogramid', 'vacancy.datecreated',
    )),
    ('update-2012-07-06.sql', 'oscar', '', ('mygroup.default_billing_form',)),
    ('update-2012-07-10.sql', 'oscar', '', ('formonarenhanced.sent_to_born',)),
    ('update-2012-07-11.sql', 'oscar', '', ('pagemonitor.pageid',)),
    ('update-2012-07-18.sql', 'oscar', '', (
        'providerpreference.encryptedmyoscarpassword',
    )),
    ('update-2012-07-19.sql', 'oscar', '', ('printresourcelog',)),
    ('update-2012-07-26.sql', 'oscar', '', (
        'eyeform_macro_def', 'eyeform_macro_billing',
    )),
    ('update-2012-08-09.sql', 'oscar', '', ('formintakehx',)),
    ('update-2012-08-23.sql', 'oscar', 'on', ('billing_on_premium',)),
    ('update-2012-09-18.sql', 'oscar', '', ('formcounseling',)),
    ('update-2012-09-28.sql', 'oscar', '', ('formnoshowpolicy',)),
    ('update-2012-10-01.sql', 'oscar', '', (
        'studydata.keyname', 'providerstudy',
    )),
    ('update-2012-10-17.sql', 'oscar', '', ('workflow',)),
    ('update-2012-10-19.sql', 'oscar', '', ('formselfassessment',)),
    ('update-2012-10-22.sql', 'oscar', 'on', ('frm_labreq_preset',)),
    ('update-2012-10-23.sql', 'oscar', 'on', (
        'formlabreq10.patientchartno', 'formlabreq07.patientchartno',
    )),
    ('update-2012-10-25.sql', 'oscar', 'on', ('formpositionhazard',)),
    ('update-2012-10-31.sql', 'oscar', '', ('validations.maxvalue1',)),
    ('update-2012-11-09.sql', 'oscar', '', (
        'vacancy.vacancyname', 'vacancy_client_match',
    )),
    ('update-2012-11-14.sql', 'oscar', '', ('oscarcode',)),
    ('update-2012-12-01.sql', 'oscar', '', (
        'demographiccontact.consenttocontact', 'demographiccontact.active',
    )),
    ('update-2012-12-16.sql', 'oscar', '', (
        'institution', 'department', 'institutiondepartment',
    )),
    ('update-2012-12-18.sql', 'oscar', '', ('casemgmt_note_lock',)),
    ('update-2012-12-23.sql', 'oscar', '', ('facility.enablephoneencounter',)),
    ('update-2012-12-31.sql', 'oscar', '', (
        'client_referral.select_vacancy',
    )),
    ('update-2013-01-10.sql', 'oscar', '', (
        'professionalspecialists.institutionid',
        'professionalspecialists.departmentid',
    )),
    ('update-2013-01-15.1.sql', 'oscar', '', ('facility.registrationintake',)),
    ('update-2013-01-15.sql', 'oscar', '', ('client_referral.vacancy_id',)),
    ('update-2013-01-29.sql', 'oscar', '', ('facility.displayallvacancies',)),
    ('update-2013-01-30.1.sql', 'oscar', '', (
        'vacancy_client_match.proportion',
    )),
    ('update-2013-01-30.sql', 'oscar', '', ('default_issue',)),
    ('update-2013-02-02.sql', 'oscar', 'on', ('formlabreq10.letterhead',)),
    ('update-2013-02-22.sql', 'oscar', '', (
        'facility.assignnewvacancyticklerprovider',
        'facility.assignnewvacancyticklerdemographic',
    )),
    ('update-2013-02-23.sql', 'oscar', '', (
        'facility.assignrejectedvacancyapplicant',
    )),
    ('update-2013-02-25.sql', 'oscar', '', (
        'facility.vacancywithdrawnticklerprovider',
        'facility.vacancywithdrawnticklerdemographic',
        'vacancy.statusupdateuser', 'vacancy.statusupdatedate',
    )),
    ('update-2013-03-06.sql', 'oscar', '', ('default_issue.update_time',)),
    ('update-2013-04-29.sql', 'oscar', '', (
        'demographicqueryfavourites.demoids',
    )),
    ('update-2013-05-01.sql', 'oscar', '', ('demographicextarchive',)),
    ('update-2013-05-02-bc.sql', 'oscar', 'bc', ('labpatientphysicianinfo',)),
    ('update-2013-05-23.sql', 'oscar', '', ('document.contentdatetime',)),
    ('update-2013-06-03.sql', 'oscar', '', ('custom_filter.message',)),
    ('update-2013-06-10.sql', 'oscar', '', ('lookuplist', 'lookuplistitem')),
    ('update-2013-06-27.sql', 'oscar', '', ('ctlrelationships',)),
    ('update-2013-07-04.sql', 'oscar', '', (
        'eform.showlatestformonly', 'eform_data.showlatestformonly',
    )),
    ('update-2013-07-30.sql', 'oscar', '', ('appointment.reasoncode',)),
    ('update-2013-08-06.sql', 'oscar', '', ('studydata.deleted',)),
    ('update-2013-08-14.sql', 'oscar', '', (
        'facility.enablecbiform', 'ocanstaffform.lastnameatbirth',
        'ocanstaffform.estimatedage',
    )),
    ('update-2013-08-15.sql', 'oscar', '', ('documentdescriptiontemplate',)),
    ('update-2013-09-03.sql', 'oscar', '', ('security.forcepasswordreset',)),
    ('update-2013-10-06.sql', 'oscar', '', (
        'secuserrole.lastupdatedate', 'admission.lastupdatedate',
        'labpatientphysicianinfo.lastupdatedate', 'patientlabrouting.created',
    )),
    ('update-2013-10-07.sql', 'oscar', '', (
        'formonarenhanced.pg1_genetica_risklevel',
        'formonarenhanced.pg1_geneticb_risklevel',
        'formonarenhanced.pg1_geneticc_risklevel',
        'formonarenhanced.pg1_labcustom3result_risklevel',
    )),
    ('update-2013-10-31.sql', 'oscar', '', (
        'ocansubmissionlog.submissiontype', 'ocanstaffform.referraldate',
        'ocanstaffform.admissiondate', 'ocanstaffform.serviceinitdate',
        'ocanstaffform.dischargedate',
    )),
    ('update-2013-11-05.sql', 'oscar', '', ('ornpreimplementationreportlog',)),
    ('update-2013-11-25.sql', 'oscar', '', (
        'servicerequesttoken', 'serviceaccesstoken', 'serviceclient',
    )),
    ('update-2013-12-17.sql', 'oscar', '', ('preventionslotnrs',)),
    ('update-2014-03-03.sql', 'oscar', '', (
        'sharing_affinity_domain', 'sharing_acl_definition',
        'sharing_clinic_info', 'sharing_patient_network',
        'sharing_mapping_eform', 'sharing_exported_doc',
    )),
    ('update-2014-04-08.sql', 'oscar', '', (
        'patientlabrouting.datemodified',
    )),
    ('update-2014-04-15.sql', 'oscar', '', ('raheader.filename',)),
    ('update-2014-04-16.sql', 'oscar', '', ('program.enableocan',)),
    ('update-2014-05-26.sql', 'oscar', '', ('oscarjob', 'oscarjobtype')),
    ('update-2014-06-12.sql', 'oscar', '', (
        'drugs.dispenseinternal', 'favorites.dispenseinternal', 'drugproduct',
        'drugdispensing', 'drugdispensingmapping',
    )),
    ('update-2014-06-24.sql', 'oscar', '', ('ornckdscreeningreportlog',)),
    ('update-2014-08-01.sql', 'oscar', '', ('demographiccustarchive',)),
    ('update-2014-08-25.sql', 'oscar', '', ('productlocation',)),
    ('update-2014-09-05.sql', 'oscar', '', ('faxes', 'fax_config')),
    ('update-2014-09-29.sql', 'oscar', '', ('reporttemplates.sequence',)),
    ('update-2014-10-10.sql', 'oscar', '', (
        'demographicpharmacy.preferredorder',
    )),
    ('update-2014-11-28.sql', 'oscar', '', (
        'formonarenhancedrecord', 'formonarenhancedrecordext1',
        'formonarenhancedrecordext2',
    )),
    ('update-2014-12-05.sql', 'oscar', '', (
        'faxes.statusstring', 'faxes.demographicno',
    )),
    ('update-2014-12-09.sql', 'oscar', '', ('drugproducttemplate',)),
    ('update-2014-12-17.sql', 'oscar', '', ('facility_message.programid',)),
    ('update-2015-01-19.sql', 'oscar', '', (
        'integratorprogress', 'integratorprogressitem',
    )),
    ('update-2015-01-26.sql', 'oscar', '', (
        'eyeformconsultationreport.contactid',
        'eyeformconsultationreport.contact_type',
        'eyeformconsultationreport.otherreferralid',
        'eyeformconsultationreport.siteid', 'eyeformspecshistory.note',
    )),
    ('update-2015-02-06.sql', 'oscar', '', ('appdefinition', 'appuser')),
    ('update-2015-02-12.sql', 'oscar', '', (
        'consultationresponse', 'consultresponsedoc',
    )),
    ('update-2015-02-13.sql', 'oscar', '', (
        'professionalspecialists.privatephonenumber',
        'professionalspecialists.cellphonenumber',
        'professionalspecialists.pagernumber',
        'professionalspecialists.salutation',
    )),
    ('update-2015-03-08.sql', 'oscar', '', ('contactspecialty',)),
    ('update-2015-03-17.sql', 'oscar', '', ('drugdispensing.archived',)),
    ('update-2015-03-23.sql', 'oscar', '', ('eformreporttool',)),
    ('update-2015-03-30.sql', 'oscar', '', ('icd9synonym',)),
    ('update-2015-04-07.sql', 'oscar', '', ('document.restricttoprogram',)),
    ('update-2015-04-09.bc.sql', 'oscar', 'bc', ('formbpmh',)),
    ('update-2015-04-26.sql', 'oscar', '', (
        'billing_on_item_payment', 'billing_on_transaction',
        'billing_on_payment.creator', 'billing_on_payment.total_discount',
        'billing_on_payment.total_credit', 'site.siteurl',
    )),
    ('update-2015-04-27.1.sql', 'oscar', '', (
        'preventions.restricttoprogram', 'preventions.programno',
    )),
    ('update-2015-04-27.sql', 'oscar', '', (
        'eform.programno', 'eform.restricttoprogram',
    )),
    ('update-2015-06-25.sql', 'oscar', '', (
        'professionalspecialists.hidefromview',
    )),
    ('update-2015-07-09.sql', 'oscar', '', ('dxresearch.providerno',)),
    ('update-2015-08-20.sql', 'oscar', '', ('demographiccontact.mrp',)),
    ('update-2015-09-10.sql', 'oscar', 'on', (
        'billing_on_cheader1.programno',
    )),
    ('update-2015-09-17.sql', 'oscar', '', (
        'drugproduct.datecreated', 'drugproduct.lastupdatedate',
        'drugproduct.lastupdateuser',
    )),
    ('update-2015-10-23.sql', 'oscar', '', (
        'drugs.dispensingunits', 'favorites.dispensingunits',
    )),
    ('update-2015-11-12.sql', 'oscar', '', ('security.storageversion',)),
    ('update-2015-11-16.sql', 'oscar', '', (
        'security.passwordupdatedate', 'security.pinupdatedate',
        'security.lastupdateuser', 'security.lastupdatedate',
        'securityarchive',
    )),
    ('update-2015-11-23.sql', 'oscar', '', ('hrmdocument.description',)),
    ('update-2015-11-24.sql', 'oscar', '', ('resourcestorage',)),
    ('update-2015-11-26.sql', 'oscar', '', ('mygroupprogram',)),
    ('update-2015-12-01.sql', 'oscar', '', ('document.filesignature',)),
    ('update-2015-12-07.sql', 'oscar', '', (
        'lookuplist.listtitle', 'consultationrequests.appointmentinstructions',
    )),
    ('update-2015-12-08.sql', 'oscar', '', ('reporttemplates.uuid',)),
    ('update-2016-01-10.sql', 'oscar', '', (
        'functionalcentreadmission', 'functionalcentre.enablecbiform',
        'cdsclientform.serviceinitiationdate',
    )),
    ('update-2016-01-11.sql', 'oscar', '', ('scratch_pad.status',)),
    ('update-2016-02-18.sql', 'oscar', '', ('demographiccontact.programno',)),
    ('update-2016-02-19.sql', 'oscar', '', (
        'consultationrequests.lastupdatedate',
        'professionalspecialists.eformid', 'consultationrequests.fdid',
        'consultationrequests.source',
    )),
    ('update-2016-03-10.sql', 'oscar', '', (
        'eformreporttool.startdate', 'eformreporttool.enddate',
    )),
    ('update-2016-03-15.sql', 'oscar', '', ('bornpathwaymapping',)),
    ('update-2016-03-30.sql', 'oscar', '', ('consent', 'consenttype')),
    ('update-2016-04-15.sql', 'oscar', '', (
        'encountertype', 'programencountertype',
    )),
    ('update-2016-04-25-bc.sql', 'oscar', 'bc', ('billingperclimit',)),
    ('update-2016-04-28.sql', 'oscar', '', ('reporttemplates.category',)),
    ('update-2016-06-06.sql', 'oscar', '', (
        'resident_oscarmsg', 'messagetbl.type', 'messagetbl.type_link',
        'msgdemomap.id', 'provider.supervisor', 'oscar_msg_type',
    )),
    ('update-2016-06-16.sql', 'oscar', '', ('fax_config.senderemail',)),
    ('update-2016-07-15.sql', 'oscar', '', ('dashboard', 'indicatortemplate')),
    ('update-2016-07-19.sql', 'oscar', '', (
        'demographicsite', 'site_role_mpg',
    )),
    ('update-2016-08-30.sql', 'oscar', '', (
        'tickler_category', 'tickler.category_id', 'preventionsbilling',
    )),
    ('update-2016-12-02.sql', 'oscar', '', ('indicatortemplate.shared',)),
    ('update-2017-01-19.sql', 'oscar', '', (
        'program_provider.lastupdateuser', 'program_provider.lastupdatedate',
    )),
    ('update-2017-01-31.sql', 'oscar', '', ('oncallclinicdates',)),
    ('update-2017-02-16.sql', 'oscar', '', (
        'contacttype', 'programcontacttype',
    )),
    ('update-2017-03-09.sql', 'oscar', '', ('drugs.short_term',)),
    ('update-2017-04-04.sql', 'later', '', ('integratorfilelog',)),
    ('update-2017-07-20.sql', 'oscar', '', ('issue.archived',)),
    ('update-2017-08-24.sql', 'oscar', '', ('eform.disableupdate',)),
    ('update-2017-10-18.sql', 'oscar', '', (
        'demographiccontact.contacttypeid',
    )),
    ('update-2017-10-24.sql', 'later', '', (
        'resourcestorage.update_date', 'resourcestorage.reference_date',
        'surveydata.period', 'surveydata.randomness', 'surveydata.version',
        'surveillancedata',
    )),
    ('update-2018-01-08.sql', 'later', '', (
        'cvcmedication', 'cvcmedicationgtin', 'cvcmedicationlotnumber',
        'cvcimmunization', 'preventions.snomedid', 'cvcmapping',
    )),
    ('update-2018-01-15.sql', 'later', '', (
        'provider.practitionernotype', 'providerarchive.practitionernotype',
    )),
    ('update-2018-01-31.sql', 'later', '', (
        'indicatortemplate.metricsetname', 'indicatortemplate.metriclabel',
    )),
    ('update-2018-02-16.sql', 'oscar', '', ('contact.programno',)),
    ('update-2018-05-06.sql', 'later', '', ('consent.deleted',)),
    ('update-2018-05-31.sql', 'later', '', ('view.providerno',)),
    ('update-2018-07-23.sql', 'later', '', (
        'dhirsubmissionlog', 'borntransmissionlog.demographicno',
        'borntransmissionlog.type', 'borntransmissionlog.httpresult',
        'borntransmissionlog.httpheaders',
        'borntransmissionlog.contentlocation',
    )),
    ('update-2018-10-02.sql', 'later', '', ('oscarjob.config',)),
    ('update-2018-10-18.sql', 'later', '', (
        'consenttype.providerno', 'consenttype.remoteenabled',
    )),
    ('update-2018-11-09.sql', 'later', '', ('appointmentsearch',)),
    ('update-2019-02-22.sql', 'later', '', (
        'demographic.middlenames', 'demographic.roster_enrolled_to',
        'demographicarchive.middlenames',
        'demographicarchive.roster_enrolled_to',
    )),
    ('update-2019-02-25.sql', 'later', '', (
        'consultationrequestsarchive', 'consultationrequestextarchive',
    )),
    ('update-2019-02-26.sql', 'later', '', (
        'document.receiveddate', 'document.abnormal', 'documentextrareviewer',
    )),
    ('update-2019-03-02.sql', 'later', '', ('allergies.nondrug',)),
    ('update-2019-03-04.sql', 'later', '', (
        'drugs.protocol', 'drugs.priorrxprotocol', 'drugs.pharmacyid',
    )),
    ('update-2019-03-07.sql', 'later', '', (
        'flowsheetusercreated.createdby', 'flowsheetusercreated.scope',
        'flowsheetusercreated.scopeproviderno',
        'flowsheetusercreated.scopedemographicno',
        'flowsheetusercreated.template', 'flowsheetusercreated.xmlcontent',
    )),
    ('update-2019-03-08.sql', 'later', '', ('preventionreport',)),
    ('update-2019-03-11.sql', 'later', '', (
        'hrmdocument.formattedname', 'hrmdocument.gender',
        'hrmdocument.recipientid', 'hrmdocument.recipientproviderno',
        'hrmdocument.subclassname', 'hrmlogentry',
    )),
    ('update-2019-03-12.sql', 'later', '', ('olisresults', 'olisquerylog')),
    ('update-2019-03-28.sql', 'later', '', (
        'groupmembers_tbl.facilityid',
        'groupmembers_tbl.destinationfacilityid',
        'messagelisttbl.destinationfacilityid',
        'messagelisttbl.sourcefacilityid', 'oscar_msg_type.code',
        'msgintegratordemomap',
    )),
    ('update-2019-04-10.sql', 'later', '', ('appdefinition.consenttypeid',)),
    ('update-2019-06-13.sql', 'later', '', ('serviceclient.lifetime',)),
    ('update-2019-07-12.1.sql', 'later', '', ('iso36612',)),
    ('update-2019-07-12.sql', 'later', '', (
        'demographic.residentialaddress', 'demographic.residentialcity',
        'demographic.residentialprovince',
        'demographicarchive.residentialaddress',
        'demographicarchive.residentialcity',
        'demographicarchive.residentialpostal',
    )),
    ('update-2019-10-09.sql', 'later', '', ('eformdocs',)),
    ('update-2019-10-30.sql', 'later', '', (
        'demographic.consenttouseemailforcare',
    )),
    ('update-2020-04-13.sql', 'later', '', (
        'demographicpharmacy.consenttocontact',
        'consultationrequests.demographiccontactid',
    )),
    ('update-2020-04-24.sql', 'later', '', ('faxclientlog.transactiontype',)),
    ('update-2020-05-31.sql', 'later', '', ('systempreferences',)),
    ('update-2020-06-26.sql', 'later', '', (
        'hrmdocumentsubclass.sendingfacilityid',
        'hrmcategory.sendingfacilityid',
    )),
    ('update-2020-11-05.sql', 'later', '', ('bcpeligiblecodes',)),
    ('update-2020-11-09.sql', 'later', '', ('incominglabrulestype',)),
    ('update-2020-12-08.sql', 'later', '', ('rbt_groups',)),
    ('update-2021-01-15_bc_only.sql', 'later', 'bc', ('formecares',)),
    ('update-2021-06-03.sql', 'later', '', (
        'allergies.atc', 'allergies.reaction_type',
    )),
    ('update-2021-09-03.sql', 'later', '', (
        'read_lab', 'hrmdocumenttoprovider.filed',
    )),
    ('update-2021-10-20.sql', 'later', '', (
        'formbcar2020', 'formbcar2020data', 'formbcar2020text',
    )),
    ('update-2022-01-03.sql', 'later', '', (
        'document.report_media', 'document.sent_date_time', 'document_review',
    )),
    ('update-2022-01-30.sql', 'later', '', ('fax_config.accountname',)),
    ('update-2022-05-13.sql', 'later', '', ('drugs.demographic_contact_id',)),
    ('update-2023-02-20.sql', 'later', '', (
        'providerpreferenceappointmentscreeneform.eformname',
    )),
    ('update-2023-03-30.sql', 'later', '', ('tickler.creation_date',)),
    ('update-2023-05-17.sql', 'later', '', ('form_boolean_value',)),
    ('update-2023-08-16.sql', 'later', '', ('fax_config.download',)),
    ('update-2023-11-15.sql', 'later', '', (
        'fax_config.gatewayname', 'fax_config.faxreply',
    )),
    ('update-2023-12-13.sql', 'later', '', (
        'professionalspecialists.province',
    )),
    ('update-2024-01-09.sql', 'later', '', (
        'demographic.genderid', 'demographic.pronoun', 'demographic.pronounid',
        'demographicarchive.genderid', 'demographicarchive.pronoun',
        'demographicarchive.gender',
    )),
    ('update-2024-01-30.sql', 'later', '', (
        'demographic.pref_name', 'demographicarchive.pref_name',
    )),
    ('update-2024-01-31.sql', 'later', '', (
        'providerpreference.defaultbillinglocation',
        'providerpreference.defaultslicode',
    )),
    ('update-2024-03-05.sql', 'later', '', (
        'erefer_attachment', 'erefer_attachment_data',
    )),
    ('update-2024-04-22.sql', 'later', '', ('pharmacyinfo.uid',)),
    ('update-2024-04-30.sql', 'later', '', ('eform.stable', 'eform.errorlog')),
    ('update-2024-05-28.sql', 'later', '', (
        'emailconfig', 'emaillog', 'emailattachment',
    )),
    ('update-2024-11-25.sql', 'later', '', ('digitalsignature.moduletype',)),
    ('update-2024-12-04.sql', 'later', '', (
        'prescription.digital_signature_id',
    )),
    ('update-2025-01-29.sql', 'later', '', ('emaillog.internalcomment',)),
    ('update-2025-02-27.sql', 'later', '', (
        'security.usingmfa', 'security.mfasecret',
    )),
)
# === END GENERATED SCHEMA PATCHES ===

#: the names above bind() rebinds -- the PER-PROVINCE part of the data --
#: and their module-level values captured BEFORE any bind can run, so
#: bind() can always return to the default profile instead of being a
#: one-way switch. load_manifest() re-takes the snapshot when the data
#: is replaced.
_PROFILE_NAMES = [
    'SCHEMA_MAP_VERSION',
    'O19_PROFILE',
    'PATIENT_DATA_TABLES',
    'KNOWN_TABLES',
    'B3_FLAGGED_COLUMNS',
    'CHARSET_SCAN',
    'STOCK_ROLE_NAMES',
]
_DEFAULT_PROFILE = dict((n, globals()[n]) for n in _PROFILE_NAMES)

#: every module-level name the generated block defines: what
#: load_manifest() may replace, and nothing else
_MANIFEST_NAMES = (
    'SCHEMA_MAP_VERSION', 'O19_PROFILE', 'SUPPORTED_PROVINCES',
    'REQUIRED_TABLES', 'PATIENT_DATA_TABLES', 'KNOWN_TABLES',
    'B3_FLAGGED_COLUMNS', 'CHARSET_SCAN', 'DROPPED_PROP_PREFIXES',
    'DROPPED_PROP_KEYS', 'STOCK_ROLE_NAMES', 'LEGACY_PREVENTION_TYPES',
    'APPOINTMENT_STATUS_RULES', 'PROFILES',
)


def bind(province):
    """Point this file's per-province names at `province`'s profile.

    Returns the profile name now bound. A province this build does not
    carry leaves the data unchanged, and the province gate in
    run_checks() then refuses the host rather than assessing it against
    another province's rulings.
    """
    data = PROFILES.get(province)
    if data is None and province == _DEFAULT_PROFILE['O19_PROFILE']:
        data = _DEFAULT_PROFILE
    if data is not None:
        globals().update(data)
    return O19_PROFILE


def load_manifest(data):
    """Replace the inlined data above with `data`, the preflight manifest
    the carlos-emr package ships (carlos_ctl.o19manifest.load(
    "o19-preflight")), and rebind to its default profile.

    IMPORT MODE calls this before run_checks(): the inlined block is the
    copy this file was released with, and the installed carlos-emr's
    manifest is the schema the import will actually target -- the two
    version independently since the package split. A standalone
    assessment never calls it; `carlos-ctl o19-preflight
    --write-standalone` writes a copy with the installed manifest inlined
    instead, so the clinic-side file needs nothing beside itself.

    Returns the manifest version now loaded. Only the generated names
    are replaced; an unknown key in `data` is an error rather than a
    stray global.
    """
    global _DEFAULT_PROFILE
    unknown = sorted(set(data) - set(_MANIFEST_NAMES))
    if unknown:
        raise ValueError("preflight manifest carries unknown keys: {0}"
                         .format(", ".join(unknown)))
    missing = sorted(set(_MANIFEST_NAMES) - set(data))
    if missing:
        raise ValueError("preflight manifest lacks keys: {0}"
                         .format(", ".join(missing)))
    globals().update(data)
    _DEFAULT_PROFILE = dict((n, globals()[n]) for n in _PROFILE_NAMES)
    return SCHEMA_MAP_VERSION


BLOCKER = "blocker"
ADVISORY = "advisory"
INFO = "info"
KEEP_UNREPAIRABLE_TEXT = "keep-unrepairable-text"
#: the blocker classes an assessment can acknowledge (a subset of the
#: import verb's --accept classes; a typo must not read as "accepted")
APPOINTMENT_STATUS_ACCEPT = "appointment-status-codes"
#: B4: the clinic accepts that CARLOS shows locked OSCAR notes to every
#: reader of the chart (it has no note lock) and imports them anyway
LOCKED_NOTES_ACCEPT = "locked-notes"
ACCEPT_IDS = ("archived-forms", "unknown-as-archive", "olis-gone",
              "dropped-columns", "carry-credentials", "charset-repair",
              KEEP_UNREPAIRABLE_TEXT, APPOINTMENT_STATUS_ACCEPT,
              LOCKED_NOTES_ACCEPT)
#: copy-class tables whose rows are live credentials (OAuth consumer
#: secrets, signing keys); mirrors o19map_schema.CREDENTIAL_TABLES
CREDENTIAL_TABLES = ("ServiceClient", "ServiceAccessToken", "oscarKeys", "publicKeys")

# exit code for "the check itself failed" — distinct from every verdict
EXIT_TOOL_ERROR = 3

#: Findings for checks that must be completed on the target server.
#: render_text repeats them beside the bundling recipe: a `go` above
#: that recipe otherwise reads as a green light for the whole import.
UNMEASURED_FINDING_IDS = ("column-checks-deferred", "charset-b8-unmeasured",
                          "charset-exact-unmeasured")

#: the finding whose data are view names the bundling recipe must
#: exclude. render_text appends its --ignore-table flags to the
#: mysqldump line, so the recipe an operator copies is one that works on
#: THIS schema rather than the generic one that would fail at P1.
VIEWS_FINDING = "views-block-the-restore"

# Core-table inventory reported as sanity anchors for later row-parity.
# Both claim headers are listed: billing_on_cheader1 is Ontario's and
# absent from a BC clinic, `billing` is the province-neutral invoice
# table BC bills through. An absent one is reported as absent rather
# than counted, so naming both leaves every province with a billing
# anchor instead of only Ontario.
INVENTORY_TABLES = [
    "demographic", "provider", "security", "appointment", "casemgmt_note",
    "document", "drugs", "hl7TextMessage", "eform_data", "preventions",
    "billing_on_cheader1", "billing", "tickler",
]

# UTF-8 bytes of a double-encoded latin1 lead byte ("A-tilde" = C3 83):
# their presence in narrative text is the classic OSCAR mojibake signature.
MOJIBAKE_HEX = "C383"

#: one repair hop, exactly as the ETL applies it per row (a deliberate
#: copy of o19etl.REPAIR_TEMPLATE, pinned by
#: tests/test_sql_escape_contract.py). The B8 stop asks whether the
#: repair is a FIXED POINT: text that still looks double-encoded after
#: one hop was encoded more than twice and cannot be repaired here.
REPAIR_TEMPLATE = "CONVERT(BINARY CONVERT({0} USING latin1) USING utf8mb4)"
#: the mojibake byte signature (o19etl.MOJIBAKE_MARKER_RE). It needs a
#: regex engine that understands \x{} escapes: the Spencer engine of
#: MySQL < 8 / MariaDB < 10.0.5 reads it as a literal bracket
#: expression, so it is only used behind _hex_escape_regexp_supported().
_MOJIBAKE_LATIN = r"[\\x{C3}\\x{C2}][\\x{80}-\\x{BF}]"
# Windows-1252 forms of UTF-8 punctuation such as â€ and â„¢.
_MOJIBAKE_PUNCTUATION = r"\\x{E2}(?:\\x{20AC}|\\x{201E}\\x{A2})"
MOJIBAKE_MARKER_RE = "'{0}'".format(_MOJIBAKE_LATIN)
TEXT_ENCODING_MARKER_RE = "'(?:{0}|{1})'".format(
    _MOJIBAKE_LATIN, _MOJIBAKE_PUNCTUATION)
#: proves the engine really understands the escape: a latin1 'Ã©' must
#: match and plain ASCII must not. Spencer answers 0 to both (or errors
#: on the reversed range), which is what makes the two-sided test
#: necessary -- a one-sided probe cannot tell "no match" from "no engine"
MOJIBAKE_MARKER_PROBE = (
    "SELECT CONVERT(0xC3A9 USING latin1) REGEXP {0}, 'ab' REGEXP {0}"
    .format(MOJIBAKE_MARKER_RE))


def finding(fid, severity, title, detail="", accept=None, data=None):
    """One report entry. `accept` names the `--accept` class that clears a
    blocker (omitted when nothing can); `data` carries the structured
    detail the JSON report keeps and the text rendering summarises."""
    f = {"id": fid, "severity": severity, "title": title, "detail": detail}
    if accept:
        f["accept"] = accept
    if data is not None:
        f["data"] = data
    return f


_UNESCAPE = {"n": "\n", "t": "\t", "r": "\r", "f": "\f"}


def _unescape_property(text):
    r"""Undo `java.util.Properties` value escapes (`\n`, `\t`, `\r`,
    `\f`, `\uXXXX`, and `\x` -> `x` for anything else).

    A malformed `\u` escape is a file `java.util.Properties` rejects
    outright, so it is not silently passed through."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "u":
                if not re.match(r"[0-9A-Fa-f]{4}$", text[i + 2:i + 6]):
                    # java.util.Properties rejects this file outright
                    raise ValueError("malformed \\uXXXX escape in "
                                     "properties text")
                out.append(chr(int(text[i + 2:i + 6], 16)))
                i += 6
                continue
            out.append(_UNESCAPE.get(nxt, nxt))
            i += 2
            continue
        out.append(c)
        i += 1
    return _join_surrogates("".join(out))


def _join_surrogates(text):
    """Two adjacent \\uXXXX escapes forming a UTF-16 pair decode to one
    character (the rule java.util.Properties applies); an unpaired
    surrogate is kept (mirrors o19props._join_surrogates)."""
    if not any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        return text
    out = []
    i = 0
    while i < len(text):
        cp = ord(text[i])
        if (0xD800 <= cp <= 0xDBFF and i + 1 < len(text)
                and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF):
            out.append(chr(0x10000 + ((cp - 0xD800) << 10)
                           + ord(text[i + 1]) - 0xDC00))
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def parse_properties_text(text):
    """Active key/value pairs with java.util.Properties semantics ('=', ':'
    or whitespace separators, backslash line continuation, escapes,
    trailing whitespace preserved); last occurrence wins. Mirrors
    o19props.parse_properties_text (this file must stay standalone)."""
    props = {}
    logical = []
    # java.util.Properties ends a line at \n, \r or \r\n only (never at
    # \f, \x85 or the other characters str.splitlines() honours) and
    # strips only space, tab and form feed
    physical = re.split(r"\r\n|\r|\n", text)
    # a continuation backslash on the last physical line still yields the
    # record (Java drops the backslash and keeps the pair)
    physical.append("")
    for raw in physical:
        line = raw.lstrip(" \t\f")
        if not logical and (not line or line[0] in ("#", "!")):
            continue
        # an odd run of trailing backslashes: the LAST one continues the
        # line, the rest are escaped backslashes that stay in the value
        if (len(line) - len(line.rstrip("\\"))) % 2 == 1:
            logical.append(line[:-1])
            continue
        logical.append(line)
        full = "".join(logical)
        logical = []
        j = 0
        key_chars = []
        while j < len(full):
            c = full[j]
            if c == "\\" and j + 1 < len(full):
                key_chars.append(full[j:j + 2])
                j += 2
                continue
            if c in "=: \t\f":
                break
            key_chars.append(c)
            j += 1
        key = _unescape_property("".join(key_chars))
        if not key:
            continue
        rest = full[j:].lstrip(" \t\f")
        if rest[:1] in ("=", ":"):
            rest = rest[1:].lstrip(" \t\f")
        props[key] = _unescape_property(rest)
    return props


def parse_properties(path):
    """Active key=value pairs of a java .properties file (last wins)."""
    with open(path, "rb") as fh:
        text = fh.read().decode("latin-1")
    return parse_properties_text(text)


def double_encoded_predicate(col):
    """Row predicate: `col` holds UTF-8 text that was itself stored through
    a latin1 hop (mojibake such as 'Ã©' for 'é'). Byte-ALIGNED and
    lossless by construction: the value must round-trip down to latin1
    unchanged (every char representable), those latin1 bytes must form
    valid UTF-8 (converting them back to bytes loses nothing), and the
    value must contain a non-ASCII character at all. A substring match on
    a hex dump ('%C383%') is NOT aligned and flags innocent text such as
    '1,800' — which is why this predicate exists."""
    return double_encoded_expr("`{0}`".format(col))


def double_encoded_expr(c):
    """The same test over an already-quoted SQL EXPRESSION.

    Split out from `double_encoded_predicate` because the thrice-encoded
    stop has to apply the test to the value AFTER one repair hop, which
    is an expression and not a column."""
    # normalise to utf8mb4 first: O19 tables are usually latin1, and a
    # BINARY comparison across charsets compares different byte strings
    u = "CONVERT({0} USING utf8mb4)".format(c)
    down = "CONVERT({0} USING latin1)".format(u)
    # "contains a non-ASCII character" as a byte-vs-character length test:
    # every server evaluates it identically, unlike a REGEXP class with
    # \x escapes, which the Spencer engine of MySQL < 8 / MariaDB < 10.0.5
    # (the assessment hosts) reads as a literal bracket expression
    return ("{0} IS NOT NULL AND LENGTH({1}) <> CHAR_LENGTH({1}) AND "
            "BINARY CONVERT({2} USING utf8mb4) = BINARY {1} AND "
            "BINARY CONVERT(CONVERT(BINARY {2} USING utf8mb4) USING binary) "
            "= BINARY {2}".format(c, u, down))


UTF8_BYTE_PATTERN = (
    r"\A(?:[\x00-\x7F]|[\xC2-\xDF][\x80-\xBF]|"
    r"\xE0[\xA0-\xBF][\x80-\xBF]|[\xE1-\xEC\xEE\xEF][\x80-\xBF]{2}|"
    r"\xED[\x80-\x9F][\x80-\xBF]|\xF0[\x90-\xBF][\x80-\xBF]{2}|"
    r"[\xF1-\xF3][\x80-\xBF]{3}|\xF4[\x80-\x8F][\x80-\xBF]{2})*+\z")

# MySQL/MariaDB latin1 is Windows-1252; these are its Unicode encodings.
LATIN1_UTF8_BYTE_PATTERN = (
    r"\A(?:[\x00-\x7F]|\xC2(?:[\xA0-\xBF]|[\x81\x8D\x8F\x90\x9D])|"
    r"\xC3[\x80-\xBF]|\xC5[\x92\x93\xA0\xA1\xB8\xBD\xBE]|\xC6\x92|"
    r"\xCB[\x86\x9C]|\xE2(?:\x80[\x93\x94\x98\x99\x9A\x9C\x9D\x9E"
    r"\xA0\xA1\xA2\xA6\xB0\xB9\xBA]|\x82\xAC|\x84\xA2))*+\z")


def guarded_legacy_repair_expr(expr):
    """Per-row conditional latin1->utf8mb4 repair: rows that are not
    provably double-encoded pass through untouched.

    Both branches are utf8mb4. The repaired branch is a utf8mb4 CAST,
    and a raw latin1 column in the ELSE branch is a different character
    set with a different collation derivation: MariaDB 11.8 (Ubuntu
    26.04's server, whose utf8mb4 default is utf8mb4_uca1400_ai_ci)
    refuses that CASE outright -- ERROR 1267 "Illegal mix of collations
    (utf8mb4_uca1400_ai_ci,CAST) and (latin1_swedish_ci,IMPLICIT) for
    operation 'case'" -- where 10.11 resolved it to the utf8mb4 side.
    Converting the untouched branch too costs nothing (the target column
    is utf8mb4 and a latin1 value converts losslessly) and gives the
    CASE one character set and one derivation on every server."""
    candidate = "CONVERT(CONVERT({0} USING utf8mb4) USING latin1)".format(expr)
    return ("CASE WHEN BINARY CONVERT({2} USING utf8mb4) REGEXP '{5}' THEN "
            "CASE WHEN BINARY {3} REGEXP '{4}' THEN "
            "CASE WHEN {0} THEN {1} ELSE CONVERT({2} USING utf8mb4) END "
            "ELSE CONVERT({2} USING utf8mb4) END "
            "ELSE CONVERT({2} USING utf8mb4) END").format(
        double_encoded_expr(expr), REPAIR_TEMPLATE.format(expr), expr,
        candidate, UTF8_BYTE_PATTERN.replace("\\", "\\\\"),
        LATIN1_UTF8_BYTE_PATTERN.replace("\\", "\\\\"))


# CLI-owned rules; deliberately outside the generated manifest block. The
# package imports these helpers from this standalone-capable module too.
EXACT_CHARSET_VERSION = "drugs-special-iso8859-1-v1"
EXACT_CHARSET_SCOPE = ("drugs", "special")
EXACT_CHARSET_RULES = (
    ("iso8859-1-en-dash", "C3A2C280C293", "E28093"),
    ("iso8859-1-less-or-equal", "C3A2C289C2A4", "E289A4"),
)


def _utf8_hex(value):
    return "CONVERT(UNHEX('{0}') USING utf8mb4)".format(value)


def exact_charset_match(expr, rules=None):
    u = "CONVERT({0} USING utf8mb4)".format(expr)
    return "(" + " OR ".join(
        "LOCATE(BINARY {0}, BINARY {1}) > 0".format(_utf8_hex(before), u)
        for _name, before, _after in (rules or EXACT_CHARSET_RULES)) + ")"


def exact_charset_expr(expr):
    out = "CONVERT({0} USING utf8mb4)".format(expr)
    for _name, before, after in EXACT_CHARSET_RULES:
        out = "REPLACE({0}, {1}, {2})".format(
            out, _utf8_hex(before), _utf8_hex(after))
    return out


def exact_charset_residual(expr):
    # Whole character spans, portable even on the old Spencer engine.
    # Do not reject unrelated C1/NEL characters elsewhere in a value.
    return "(" + " OR ".join(
        "LOCATE(BINARY {0}, BINARY CONVERT({1} USING utf8mb4)) > 0"
        .format(_utf8_hex("C3A2C2{0:02X}".format(n)), expr)
        for n in range(128, 160)) + ")"


def exact_charset_candidate(expr):
    # Choose from the ORIGINAL value. Chaining the decoders could accept
    # an additional encoding layer that must remain B8.
    return "CASE WHEN {0} THEN {1} ELSE {2} END".format(
        exact_charset_match(expr), exact_charset_expr(expr),
        guarded_legacy_repair_expr(expr))


def needs_another_charset_pass(expr):
    return "NOT (BINARY {0} <=> BINARY CONVERT({1} USING utf8mb4))".format(
        guarded_legacy_repair_expr(expr), expr)


def charset_marker(expr, pattern=TEXT_ENCODING_MARKER_RE):
    return ("CONVERT({0} USING utf8mb4) COLLATE utf8mb4_general_ci "
            "REGEXP {1}").format(expr, pattern)


def partial_charset_repair(expr):
    """Find values whose first pass leaves a mixed, still-encoded value."""
    candidate = REPAIR_TEMPLATE.format(expr)
    return "({0}) AND ({1}) AND NOT ({2})".format(
        double_encoded_expr(expr), charset_marker(candidate),
        double_encoded_expr(candidate))


def exact_charset_bad_candidate(expr, protect_charset_residuals=True):
    pattern = TEXT_ENCODING_MARKER_RE if protect_charset_residuals else MOJIBAKE_MARKER_RE
    repeated = needs_another_charset_pass(expr)
    residual = ("CONVERT({0} USING utf8mb4) COLLATE utf8mb4_bin "
                "REGEXP '[\\\\x{{E2}}][\\\\x{{80}}-\\\\x{{9F}}]'").format(expr)
    return "{0} IS NOT NULL AND ({1} OR {2} OR {3})".format(
        expr, residual, charset_marker(expr, pattern), repeated)


def validated_charset_repair(expr, exact=False, protect_charset_residuals=True):
    """Carry the original value when one approved repair leaves doubt."""
    candidate = (exact_charset_candidate(expr) if exact else
                 guarded_legacy_repair_expr(expr))
    bad = (exact_charset_bad_candidate(candidate, protect_charset_residuals) if exact else
           needs_another_charset_pass(candidate))
    if not exact and protect_charset_residuals:
        bad = "({0}) OR ({1})".format(bad, charset_marker(candidate))
    return "CASE WHEN {0} THEN CONVERT({1} USING utf8mb4) ELSE {2} END".format(
        bad, expr, candidate)


def checked_charset_count(query, qualified_table, where):
    rows = query("SELECT COUNT(*) FROM {0} WHERE {1}; "
                 "SHOW COUNT(*) WARNINGS".format(qualified_table, where))
    if (len(rows) != 2 or any(len(r) != 1 for r in rows)
            or not all(str(r[0]).isdigit() for r in rows)):
        raise RuntimeError("incomplete charset count/warning result")
    n, warnings = (int(r[0]) for r in rows)
    if warnings:
        raise RuntimeError("charset candidate produced {0} SQL warning(s)"
                           .format(warnings))
    return n


def exact_charset_counts(query, qualified_table, expr, protect_charset_residuals=True):
    """Authoritative modern-server scan. Counts are read-only and checked.

    The candidate is named once in a derived table to keep the residual
    searches from multiplying the SQL text of its guarded conversions.
    """
    candidate = exact_charset_candidate(expr)
    relation = "(SELECT {0} AS original, {1} AS candidate FROM {2}) enc" \
        .format(expr, candidate, qualified_table)
    known = exact_charset_match("original")
    changed = "NOT (BINARY candidate <=> BINARY " \
        "CONVERT(original USING utf8mb4))"
    bad = exact_charset_bad_candidate("candidate", protect_charset_residuals)
    repairable = "({0} OR {1}) AND NOT ({2})".format(known, changed, bad)
    result = {
        "rows": checked_charset_count(query, relation, repairable),
        "bad": checked_charset_count(query, relation, bad),
        "rules": {},
    }
    for rule in EXACT_CHARSET_RULES:
        result["rules"][rule[0]] = checked_charset_count(
            query, relation, "{0} AND NOT ({1})".format(
                exact_charset_match("original", (rule,)), bad))
    return result


def guarded_charset_supported(query):
    # MySQL 8's Unicode regex engine rejects binary strings. Source
    # assessments there must retain the portable path and disclose what
    # could not be measured instead of rejecting an otherwise valid DB.
    try:
        value = _utf8_hex("436166C383C2A9")
        rows = query("SELECT HEX({0}); SHOW COUNT(*) WARNINGS".format(
            guarded_legacy_repair_expr(value)))
        return rows == [["436166C3A9"], ["0"]]
    except Exception:
        return False



def _ident(name):
    """Backtick-quote an identifier so EVERY table name the dump carries
    can be counted — a vendor-fork table with an unusual name must be
    checked, never filtered out of the unknown-table blocker."""
    return "`" + name.replace("`", "``") + "`"


#: The client's bare prompting forms: refused because every check runs a
#: fresh client process, so each one would prompt again.
INTERACTIVE_PROMPT_ARGS = ("-p", "--password")


def refused_client_arg_shape(mysql_args):
    """The SHAPE of a client argument that carries or prompts for the
    password, if any -- never the argument itself.

    A bare -p / --password would PROMPT once per query (every check is a
    fresh client process); an attached -pSECRET / --password=SECRET puts
    the credential in the process list and in any diagnostic that echoes
    argv. The password must come from --mysql-password-file (MYSQL_PWD)
    or a client defaults file. What comes back is a description built
    from this module's own constants -- not a substring of argv, not
    even the bare `-p` -- because main() prints it in the refusal, and
    a reader (or a scanner following argv into a print) must be able to
    see that no credential can reach stderr through it. The name says
    what it returns for the same reason: this is not a password
    accessor."""
    for a in mysql_args:
        for known in INTERACTIVE_PROMPT_ARGS:
            if a == known:
                return "'{0}' (interactive prompt)".format(known)
        if a.startswith("--password="):
            return "'--password=...' (password in argv)"
        if a.startswith("-p") and not a.startswith("--"):
            return "'-p...' (password in argv)"
    return None


def interactive_password_arg(mysql_args):
    """Back-compat name: the bare prompting form, if present."""
    for a in mysql_args:
        if a in INTERACTIVE_PROMPT_ARGS:
            return a
    return None


def make_cli_query(mysql_cmd, mysql_args, db, env=None):
    """Return query(sql) -> list of rows (lists of strings) via the CLI.
    env, when given, replaces the client's environment (used to hand the
    password over as MYSQL_PWD instead of argv). Statements travel via
    stdin; a failure raises RuntimeError carrying the CLIENT'S stderr
    (never the argv, which may hold credentials)."""
    def query(sql):
        argv = [mysql_cmd] + list(mysql_args) + \
            ["--default-character-set=utf8mb4", "--skip-raw", "-N", "-B", db]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)
        out, err = proc.communicate(sql.encode("utf-8"))
        if proc.returncode != 0:
            message = err.decode("utf-8", "replace").strip()
            raise RuntimeError(message.splitlines()[-1] if message
                               else "client exited {0}".format(
                                   proc.returncode))
        text = out.decode("utf-8", "replace")
        # batch output escapes \0 \t \n \\ in values; only "\n" ends a
        # row, and each value is decoded after the split (an indicator
        # template's line breaks must not glue the escape letter onto the
        # next word)
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return [[_unescape_batch(v) for v in line.split("\t")]
                for line in lines]
    return query


_BATCH_ESCAPES = {"0": "\0", "t": "\t", "n": "\n", "\\": "\\"}


def _unescape_batch(value):
    """Undo the client's batch-mode escaping of one value. (SQL NULL is
    printed as the four letters NULL, like a stored string 'NULL'; the
    checks here only count and list NOT NULL columns, so nothing needs
    to tell the two apart.)"""
    if "\\" not in value:
        return value
    out = []
    i = 0
    n = len(value)
    while i < n:
        c = value[i]
        if c == "\\" and i + 1 < n and value[i + 1] in _BATCH_ESCAPES:
            out.append(_BATCH_ESCAPES[value[i + 1]])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _sql_literal(value):
    """Escape a string for a single-quoted SQL literal.

    A deliberate copy of carlos_ctl.util.sql_escape: this file is carried
    alone to a 2014-era OSCAR 19 server and may import nothing from the
    package. The two are pinned against each other by
    tests/test_sql_escape_contract.py, because this copy had already lost
    the NUL case while the other three kept it -- reachable only from
    manifest constants today, but the next caller to reach for it with a
    clinic value would have got the weaker escape.

    CR is escaped for the transport, not for the server: statements go to
    the mysql CLI on stdin, which strips the CR of a CRLF as a line
    terminator before the server parses them -- inside a quoted literal
    too (measured on MariaDB 10.11: `'a\r\nb'` stored as `a\nb`)."""
    return (value.replace("\\", "\\\\").replace("'", "\\'")
            .replace("\0", "\\0").replace("\r", "\\r"))


def _like_prefix(value):
    """A LIKE pattern matching values that start with `value` literally."""
    return _sql_literal(value).replace("_", "\\_").replace("%", "\\%") + "%"


def _chunks(seq, size):
    """`seq` in slices of at most `size`. IN () lists go to the batch
    client as one command line, so the long exact-key list is split."""
    return [seq[i:i + size] for i in range(0, len(seq), size)]


_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def dropped_table_references(text, dropped_tables):
    """Table names of removed modules that a free-text SQL/XML template
    mentions as whole words (dashboard indicators keep SQL in XML)."""
    if not text:
        return []
    # case-insensitive: the O19 host may have run with
    # lower_case_table_names=1, so a template may spell a table either way
    words = set(w.lower() for w in _WORD_RE.findall(text))
    return sorted(t for t in dropped_tables if t.lower() in words)


#: the two server errors that mean "this table or column is not at this
#: patch level": 1146 unknown table, 1054 unknown column.
_ABSENT_OBJECT_CODES = ("1054", "1146")
_ERROR_CODE_RE = re.compile(r"ERROR\s+(\d+)")
#: the English texts, for a client that reports no numeric code. NOT a
#: bare "doesn't exist": MariaDB's 1932 reads "doesn't exist in engine"
#: and means a CORRUPT table, which must stay a hard no-go rather than
#: be waved through as patch-level variance.
_ABSENT_OBJECT_TEXT_RE = re.compile(
    r"Unknown column|doesn't exist(?!\s+in\s+engine)", re.I)


def _absent_object(text):
    """True when a failed query names a table or column the dump does not
    carry. The importer anticipates patch-level variance -- a lower patch
    level simply lacks columns the manifest's superset knows, and
    o19etl.effective_entry skips them WITH a report line -- so this must
    not be reported as a failed check; everything else must be, so the
    numeric code decides whenever the client gave one.

    An absent column is not automatically harmless, though: a few of them
    ARE no-flag P4 refusals (Facility.disabled, a merge key, a NOT NULL
    target column without a default). Callers that know they are asking
    about one of those must raise their own blocker rather than file the
    error here -- see check_facility_and_clinic."""
    text = text or ""
    code = _ERROR_CODE_RE.search(text)
    if code:
        return code.group(1) in _ABSENT_OBJECT_CODES
    return bool(_ABSENT_OBJECT_TEXT_RE.search(text))


#: the identifier class o19etl.IDENTIFIER_RE accepts; a name outside it
#: is refused before the first write, with no --accept
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]+$")


def _count(query, table, where=None):
    """Row count, or an ("error", message) tuple when the count could not
    be taken (missing privilege, odd storage engine, ...). Callers route
    the tuple into the query-errors blocker: an unreadable table can never
    be reported as empty."""
    sql = "SELECT COUNT(*) FROM {0}".format(_ident(table))
    if where:
        sql += " WHERE {0}".format(where)
    try:
        rows = query(sql)
        return int(rows[0][0])
    except Exception as exc:  # table missing, permission, ...
        text = str(exc).strip()
        return ("error", text.splitlines()[-1] if text else "")


# --- content digests (a deliberate copy of carlos_ctl.o19digest) ---------
#
# The clinic's live database is the ONLY place the pre-dump content can be
# measured, and this file is the only tool that runs there. It may import
# nothing from the package (see the module docstring), so the digest SQL
# exists twice; the two are pinned against each other by
# tests/test_sql_escape_contract.py, the same way `_sql_literal` and the
# property parser are.
#
# What the numbers are for: `carlos-ctl import-o19` compares them against
# the restored staging schema at P2, which is the only check that can say
# the dump, the transfer and the restore carried every VALUE rather than
# merely the right NUMBER of rows.
#
# Every part of the encoding is load-bearing; the reasoning (CONCAT_WS
# skipping NULLs, a forgeable marker, BIT_XOR blind to a deleted identical
# pair, SUM going inexact past 2^53) is written out once, in o19digest.py.

#: field separator inside a row's hashed form
DIGEST_SEP = "0x1f"
#: what a NULL contributes; it cannot collide with a value, which always
#: starts with a digit (the length prefix)
DIGEST_NULL_MARK = "'~'"
#: column types whose bytes are not text and must be HEXed. CONVERT is
#: not injective over them: measured on MariaDB 10.11, two different BIT
#: values (0xC3, 0xAA) both render as `?`, so a change between them would
#: be invisible to the digest
DIGEST_HEXED_TYPES = (
    "blob", "tinyblob", "mediumblob", "longblob",
    "binary", "varbinary", "bit",
    "geometry", "point", "linestring", "polygon",
    "multipoint", "multilinestring", "multipolygon",
    "geometrycollection",
)
#: types with ONE unambiguous string rendering, which CONVERT produces.
#: Numbers must not be HEXed instead: HEX() treats a numeric argument as
#: a longlong, so HEX(1.4) is '1' and HEX(1.5) is '2'
DIGEST_CONVERTED_TYPES = (
    "char", "varchar", "tinytext", "text", "mediumtext", "longtext",
    "enum", "set", "json",
    "tinyint", "smallint", "mediumint", "int", "integer", "bigint",
    "decimal", "numeric", "float", "double", "real",
    "date", "time", "datetime", "timestamp", "year",
    "inet4", "inet6", "uuid",
)
#: prelude every digest statement carries: a TIMESTAMP is stored as UTC
#: and RENDERED in the session's time zone (measured on MariaDB 10.11,
#: one instant reads 12:00:00 at +00:00 and 17:30:00 at +05:30), and the
#: clinic's server and the CARLOS host keep different local time. Without
#: this every table with a TIMESTAMP would disagree on a faithful
#: transfer. DATETIME is unaffected; the setting is unconditional anyway
#: so the two sides cannot differ about when it applies.
DIGEST_UTC_SESSION = "SET time_zone = '+00:00'"
#: types whose ONE value can reach megabytes (TEXT/BLOB past 64 KB, and
#: JSON, a LONGTEXT underneath). CONCAT returns NULL, not an error, when
#: its result would exceed the server's max_allowed_packet -- measured:
#: an 8.4 MB document HEXes to 16.8 MB and under the stock 16M setting
#: the length-prefixed CONCAT was NULL, filed as a NULL by the IFNULL,
#: and the table digested differently under 16M and 1G. So a large value
#: is hashed on its own first and only its 64 characters are joined.
#: HEX() itself is bounded the same way on MariaDB 11.8 (NULL with
#: warning 1301 past the setting; 10.11 did not), so a large BINARY
#: value is hashed as its raw bytes, with no rendering in between.
DIGEST_LARGE_TYPES = (
    "text", "mediumtext", "longtext", "json",
    "blob", "mediumblob", "longblob",
)
#: version of the digest document this file emits. 2: large values
#: hashed on their own, NULL-propagating row join, the `unhashed` lane.
#: 3: large binary values hashed as raw bytes, and a rendering the
#: server refuses counted in that lane rather than filed as a NULL
DIGEST_FORMAT = 4


def digest_value_expr(col, coltype):
    """The normalised, unambiguous contribution of one column.

    `coltype` is the information_schema DATA_TYPE. The clinic stores
    latin1 and live CARLOS is utf8mb4, so text is converted before
    hashing or the two sides would disagree on every accented row.

    An unrecognised type raises ValueError and the table is reported as
    unmeasured, rather than guessed at: neither rendering is safe for the
    other's types, and the wrong one gives a digest that AGREES while the
    data differs."""
    quoted = "`{0}`".format(col.replace("`", "``"))
    normalised = (coltype or "").lower()
    large = normalised in DIGEST_LARGE_TYPES
    if normalised in DIGEST_HEXED_TYPES:
        if large:
            # raw bytes: HEX() of a document is the one rendering a
            # server can refuse (bounded by max_allowed_packet on
            # MariaDB 11.8); SHA2 over the column builds none
            rendered = quoted
            length = "LENGTH({0})".format(quoted)
        else:
            rendered = "HEX({0})".format(quoted)
            length = "CHAR_LENGTH({0})".format(rendered)
    elif normalised == "float":
        # Direct character conversion keeps only six significant digits on
        # MariaDB. Widen binary32 exactly before requesting the decimal text.
        rendered = "CONVERT(({0} + 0e0) USING utf8mb4)".format(quoted)
        length = "CHAR_LENGTH({0})".format(rendered)
    elif normalised in DIGEST_CONVERTED_TYPES:
        rendered = "CONVERT({0} USING utf8mb4)".format(quoted)
        length = "CHAR_LENGTH({0})".format(rendered)
    else:
        raise ValueError(
            "column `{0}` has type {1!r}, which the digest has no "
            "rendering for; neither HEX nor CONVERT is safe for an "
            "unknown type".format(col, coltype))
    if large:
        # hashed on its own so the CONCAT joins a length and 64 hex
        # characters, never the megabytes the value may be
        piece = "CONCAT({0}, ':', SHA2({1}, 256))".format(length, rendered)
    else:
        piece = "CONCAT({0}, ':', {1})".format(length, rendered)
    # CASE on the column, not IFNULL on the piece: the marker means a
    # stored NULL only. A rendering the server refused is NULL as well,
    # and must propagate into the row hash (counted by the fourth lane)
    # rather than read as a NULL value that verified.
    return "CASE WHEN {0} IS NULL THEN {1} ELSE {2} END".format(
        quoted, DIGEST_NULL_MARK, piece)


def digest_row_hash_expr(columns, types):
    """SHA-256 of one row over `columns`, in the order given.

    CONCAT, not CONCAT_WS: every piece is non-NULL (the IFNULL above), so
    the only NULL that can reach the join is a piece the server refused
    to render, and it must make the whole row hash NULL -- which the
    fourth lane counts -- rather than be dropped from the row."""
    if not columns:
        raise ValueError("a row hash needs at least one column")
    parts = (", " + DIGEST_SEP + ", ").join(
        digest_value_expr(c, types.get(c, "")) for c in columns)
    return "SHA2(CONCAT({0}), 256)".format(parts)


def digest_sql(schema, table, columns, types, where=None):
    """Two statements: the UTC prelude, then `SELECT rows, total,
    parity, unhashed` for one table. The fourth lane counts rows whose
    hash is NULL: SUM and BIT_XOR both ignore a NULL, so without it a
    row the server would not render vanishes from the digest -- the
    same way on both sides, which would read as agreement.

    The prelude is part of the result, not decoration: every query runs
    in its own client process, so the session time zone has to be pinned
    in the same batch or a TIMESTAMP renders in whatever local time the
    clinic's host keeps. Callers must not strip or reorder it; the batch
    returns one row, since `SET` produces no result set.

    `schema` may be None, which leaves the table unqualified: the clinic
    runs one `mysql <db>` per query and has no second schema in reach."""
    h = digest_row_hash_expr(columns, types)
    ident = "`{0}`".format(table.replace("`", "``"))
    if schema is not None:
        ident = "`{0}`.{1}".format(schema.replace("`", "``"), ident)
    clause = " WHERE {0}".format(where) if where else ""
    return (
        DIGEST_UTC_SESSION + ";\n"
        "SELECT COUNT(*), "
        "IFNULL(SUM(CAST(CONV(SUBSTR({h}, 1, 16), 16, 10) "
        "AS DECIMAL(30, 0))), 0), "
        "IFNULL(BIT_XOR(CONV(SUBSTR({h}, 17, 16), 16, 10)), 0), "
        "IFNULL(SUM({h} IS NULL), 0) "
        "FROM {t}{w}".format(h=h, t=ident, w=clause))


def digest_entry(columns, rows, total, parity, unhashed):
    """One table's entry in the digest document.

    The column list travels WITH the numbers because the other side must
    hash the same columns in the same order, and must be able to say so
    when it cannot. `total` and `parity` are strings: the SUM lane is a
    DECIMAL(30, 0) and outruns a 64-bit integer, which several JSON
    readers round without saying so."""
    return {"columns": [[c, t] for c, t in columns],
            "rows": int(rows),
            "total": str(total),
            "parity": str(parity),
            "unhashed": int(unhashed)}


def column_types(query, schema_expr):
    """`{table: [(column, DATA_TYPE), ...]}` in ORDINAL_POSITION order.

    One query for the whole schema rather than one per table: a clinic
    carries ~580 of them and each query here is a fresh client process."""
    out = {}
    for row in query(
            "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = {0} "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION".format(schema_expr)):
        if len(row) >= 3 and row[0]:
            out.setdefault(row[0], []).append((row[1], row[2]))
    return out


def collect_digests(query, schema_expr, table_names, province="on",
                    db_name=None):
    """Digest every named table; return the document the bundle carries.

    A table that cannot be read is recorded in `errors` and left OUT of
    `tables`. That is the fail-closed half: the import treats a table it
    has no clinic digest for as UNVERIFIED and says so, rather than
    quietly reporting a clean transfer for the one table nobody could
    measure."""
    types_by_table = column_types(query, schema_expr)
    tables = {}
    errors = {}
    for name in sorted(table_names):
        spec = types_by_table.get(name)
        if not spec:
            # a table information_schema does not describe cannot be
            # hashed; it is almost always a permission boundary
            errors[name] = "information_schema reports no columns"
            continue
        cols = [c for c, _t in spec]
        try:
            # ValueError here is the type refusal, raised while BUILDING
            # the statement: a column whose type has no safe rendering
            # makes the whole table unmeasurable, never partly measured
            rows = query(digest_sql(None, name, cols, dict(spec)))
        except Exception as exc:                      # noqa: BLE001
            text = str(exc).strip()
            errors[name] = text.splitlines()[-1] if text else "query failed"
            continue
        if not rows or len(rows[0]) < 4:
            errors[name] = "digest query returned no row"
            continue
        try:
            entry = digest_entry(spec, int(rows[0][0] or 0),
                                 int(rows[0][1] or 0), int(rows[0][2] or 0),
                                 int(rows[0][3] or 0))
        except (TypeError, ValueError) as exc:
            # a server that answers a digest with something other than
            # four integers has not been measured; recording the table
            # as digested with zeros would read as "empty and verified"
            errors[name] = "digest query returned {0!r} ({1})".format(
                rows[0][:4], exc)
            continue
        tables[name] = entry
    return {
        "digest_format": DIGEST_FORMAT,
        "schema_map_version": SCHEMA_MAP_VERSION,
        "generated_at": datetime.datetime.now().isoformat(),
        "province": province,
        "database": db_name or "",
        "tables": tables,
        "errors": errors,
    }


class PreflightState(object):
    """Everything the check groups below share.

    ``count`` and ``count_live`` are CLOSURES that fail CLOSED: a failed
    count is recorded in ``query_errors`` (a hard no-go) or, when it names
    an object this patch level does not carry, in ``absent_objects`` (an
    INFO line), and returns 0 only so the table is not double-reported.
    They must be the SAME two closures for every group -- rebuilding them
    per group would split those two dicts and quietly change the verdict.

    ``tables`` maps the manifest spelling of a table to its live spelling
    and ``live_to_manifest`` is its inverse; both matter on a server
    running lower_case_table_names=1.
    """

    def __init__(self, query, count, count_live, findings, accepted,
                 query_errors, absent_objects, schema_expr, tables,
                 live_names, live_to_manifest, known_live_lower):
        self.query = query
        self.count = count
        self.count_live = count_live
        self.findings = findings
        self.accepted = accepted
        self.query_errors = query_errors
        self.absent_objects = absent_objects
        self.schema_expr = schema_expr
        self.tables = tables
        self.live_names = live_names
        self.live_to_manifest = live_to_manifest
        self.known_live_lower = known_live_lower


def base_table_names(query, schema_expr):
    """Every BASE TABLE in the schema, as the server spells them.

    Views are excluded deliberately: they carry no rows of their own, so
    counting or digesting one would double-report the table underneath."""
    names = []
    for row in query(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = {0} AND TABLE_TYPE = 'BASE TABLE'"
            .format(schema_expr)):
        if row and row[0]:
            names.append(row[0])
    return names


def live_table_inventory(query, findings, db_name):
    """Introspect the live schema; return what every later check reads.

    Returns ``(schema_expr, tables, live_names, live_to_manifest,
    known_live_lower)``. An exact-spelling match against the manifest
    always wins; case folding only stands in where no exact match exists,
    so a case-sensitive server holding a vendor twin reports a blocker
    rather than silently mistaking one table for the other.
    """
    # --- live table inventory --------------------------------------------
    if db_name:
        schema_expr = "'{0}'".format(db_name)
    else:
        schema_expr = "DATABASE()"
    # MySQL table names are case-insensitive on servers running
    # lower_case_table_names=1 (information_schema then reports them in
    # lower case), so every lookup against the manifest folds case and
    # `tables` maps the manifest spelling to the live spelling
    known_lower = dict((t.lower(), t) for t in KNOWN_TABLES)
    live_names = base_table_names(query, schema_expr)
    # an exact-spelling match always wins; case folding only stands in
    # when no exact match exists (lower_case_table_names=1 servers). On a
    # case-sensitive server a vendor table that differs from a manifest
    # table only by case would otherwise be mistaken for it: such twins
    # are reported as a blocker and the odd one flows to the unknown path
    tables = {}
    case_collisions = {}
    for live in sorted(live_names, key=lambda n: (n not in KNOWN_TABLES, n)):
        if live in KNOWN_TABLES:
            manifest = live
        else:
            manifest = known_lower.get(live.lower(), live)
        if manifest in tables and tables[manifest] != live:
            case_collisions.setdefault(manifest, []).append(live)
            tables[live] = live
            continue
        tables[manifest] = live
    live_to_manifest = dict((live, manifest)
                            for manifest, live in tables.items())
    known_live_lower = set(n.lower() for n in live_names)
    if case_collisions:
        findings.append(finding(
            "case-colliding-tables", BLOCKER,
            "{0} table name(s) differ from a manifest table only by case"
            .format(len(case_collisions)),
            "The server is case-sensitive and holds twins the importer "
            "cannot tell apart; rename or drop the vendor twin before "
            "shipping the dump. No --accept flag exists for this.",
            data=case_collisions))
    return (schema_expr, tables, live_names, live_to_manifest,
            known_live_lower)


_SCHEMA_WIDE_GRANT_RE = re.compile(
    r"^GRANT\s+(?P<privs>.+?)\s+ON\s+(?P<obj>\S+)\s+TO\s", re.I)


def _grant_covers_schema(line, db_lower):
    """True when one `SHOW GRANTS` line gives SELECT over the WHOLE schema.

    Only `ON *.*` and `` ON `db`.* `` prove the account can see every
    table; a table-scoped grant proves the opposite. Role-grant lines
    (`GRANT `role` TO `user``) carry no ON clause and match nothing."""
    m = _SCHEMA_WIDE_GRANT_RE.match(line.strip())
    if not m:
        return False
    privs = m.group("privs").upper()
    if "SELECT" not in privs and "ALL PRIVILEGES" not in privs:
        return False
    obj = m.group("obj").replace("`", "").rstrip(",")
    if obj == "*.*":
        return True
    return (obj.lower() == db_lower + ".*") if db_lower else False


def check_account_reach(c):
    """Whether the assessment account can SEE the whole schema at all.

    Every other check begins `if t not in tables: continue`, and
    `tables` comes from information_schema.TABLES -- which MySQL and
    MariaDB filter BY PRIVILEGE. A table the account holds no privilege
    on is not "readable but empty" (that case fails closed into
    query-errors); it is simply absent from the listing, so B1, B2, B9,
    the archive/drop counts and the charset scan all skip it without a
    word. Measured: the same database gave `go-with-acknowledgements`
    with three blockers as root and a clean `go` under an account
    granted SELECT on fifteen of its eighteen tables.

    The dump is then taken as root (render_text's own next-step block
    says so), so the bundle carries the tables the assessment never saw
    and the import raises their blockers at P2 -- against a clinic
    sign-off that covers none of them. There is no way to enumerate what
    was hidden, so the honest report is that the reach could not be
    proved: a no-go with a remedy, never a `go` over an unknown."""
    query = c.query
    findings = c.findings
    db_lower = (c.schema_expr or "").strip("'").lower()
    if c.schema_expr == "DATABASE()":
        rows = None
        try:
            rows = query("SELECT DATABASE()")
        except Exception:                                  # noqa: BLE001
            rows = None
        db_lower = (rows[0][0] or "").lower() if rows and rows[0] else ""
    try:
        grants = [r[0] for r in query("SHOW GRANTS FOR CURRENT_USER()")
                  if r and r[0]]
    except Exception as exc:                               # noqa: BLE001
        text = str(exc).strip()
        findings.append(finding(
            "account-reach-unknown", BLOCKER,
            "cannot tell whether this account sees the whole schema",
            "SHOW GRANTS failed, so the table listing every check above "
            "reads may be privilege-filtered: a table this account "
            "cannot see produces no finding at all, which is "
            "indistinguishable from a table that does not exist. Re-run "
            "as an account with SELECT on the whole schema (the "
            "documented -uroot). No --accept flag exists for this.",
            data={"SHOW GRANTS": text.splitlines()[-1] if text else ""}))
        return
    if any(_grant_covers_schema(g, db_lower) for g in grants):
        return
    findings.append(finding(
        "account-reach-partial", BLOCKER,
        "this account holds no schema-wide SELECT, so the table listing "
        "may be incomplete",
        "information_schema.TABLES is filtered by privilege: a table "
        "this account cannot see is absent from the listing, so B1, B2, "
        "B9, the archive/drop counts and the charset scan skip it "
        "silently -- a clean `go` over tables nobody looked at. The dump "
        "is taken as root and carries them anyway. Re-run as an account "
        "with SELECT on the whole schema (the documented -uroot). No "
        "--accept flag exists for this.",
        data={"tables visible to this account": len(c.live_names)}))


def check_carried_credentials(c):
    """B9: credentials the copy carries verbatim into CARLOS.

    Tokens issued by the OSCAR 19 install keep working after cutover, so
    carrying them is a sign-off, not a default."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    # --- B9: live credentials the copy carries verbatim ------------------
    carried = {}
    for t in CREDENTIAL_TABLES:
        if t in tables:
            n = count_live(t)
            if n:
                carried[t] = n
    if carried:
        findings.append(finding(
            "B9-credentials-carried", BLOCKER,
            "{0} credential table(s) carry live secrets ({1} row(s))".format(
                len(carried), sum(carried.values())),
            "OAuth client credentials, access tokens and signing keys are copied verbatim and "
            "keep working against the migrated system. Acknowledge with "
            "--accept carry-credentials and verify integrations before "
            "go-live.", accept="carry-credentials", data=carried))


def check_oauth_grants(c):
    """Refuse ambiguous or orphaned grants; report malformed credentials.

    Queries and reports contain counts only, never keys, token IDs or secrets.
    The comparison uses the target collation so a source's case variants cannot
    become an ambiguous grant after import.
    """
    for table, key, secret in (("ServiceClient", "clientKey", "clientSecret"),
                               ("ServiceAccessToken", "tokenId", "tokenSecret")):
        if table not in c.tables:
            continue
        live = c.tables[table].replace("`", "``")
        expr = "CONVERT(`{0}` USING utf8mb4) COLLATE utf8mb4_general_ci".format(key)
        duplicates = c.count_live(table,
            "{0} IN (SELECT duplicate_id FROM (SELECT {0} AS duplicate_id "
            "FROM `{1}` GROUP BY duplicate_id HAVING COUNT(*) > 1) oauth_duplicates)"
            .format(expr, live))
        if duplicates:
            c.findings.append(finding(
                "oauth-ambiguous-" + table, BLOCKER,
                "{0}: {1} rows have ambiguous OAuth identifiers".format(table, duplicates),
                "Resolve duplicate identifiers in the source before import. No credential "
                "values are shown and no accept flag bypasses this check.",
                data={"table": table, "rows": duplicates}))
        invalid = c.count_live(table,
            "`{0}` IS NULL OR `{0}` = '' OR `{1}` IS NULL OR `{1}` = ''".format(key, secret))
        if invalid:
            c.findings.append(finding(
                "oauth-malformed-" + table, ADVISORY,
                "{0}: {1} rows have missing OAuth credential material".format(table, invalid),
                "These rows are preserved but cannot authorize access. Verify the affected "
                "integration in the source; do not invent replacement credentials.",
                data={"table": table, "rows": invalid}))
    if "ServiceAccessToken" in c.tables:
        invalid = c.count_live("ServiceAccessToken",
            "`issued` IS NULL OR `lifetime` IS NULL OR `issued` <= 0 OR `lifetime` < -1")
        if invalid:
            c.findings.append(finding(
                "oauth-invalid-token-metadata", ADVISORY,
                "{0} OAuth access tokens have invalid issuance metadata".format(invalid),
                "They remain unusable; import does not renew or normalize their lifetime.",
                data={"rows": invalid}))
    if "ServiceAccessToken" in c.tables:
        live = c.tables["ServiceAccessToken"].replace("`", "``")
        for parent, field, parent_field in (("ServiceClient", "clientId", "id"),
                                             ("provider", "providerNo", "provider_no")):
            if parent not in c.tables:
                missing = c.count_live("ServiceAccessToken")
            else:
                parent_live = c.tables[parent].replace("`", "``")
                missing = c.count_live("ServiceAccessToken",
                    "`{0}` IS NULL OR NOT EXISTS (SELECT 1 FROM `{1}` oauth_parent "
                    "WHERE oauth_parent.`{2}` = `{3}`.`{0}`)"
                    .format(field, parent_live, parent_field, live))
            if missing:
                c.findings.append(finding(
                    "oauth-orphan-" + parent, BLOCKER,
                    "{0} OAuth grants refer to a missing {1}".format(missing, parent),
                    "Resolve orphaned grants in the source before import. A target seed "
                    "or newly created row could reuse a missing owner's identifier and "
                    "activate the grant for a different identity. No accept flag bypasses "
                    "this check and no credential values are shown.",
                    data={"rows": missing}))


def check_locked_notes(c):
    """B4: persistently locked casemgmt notes.

    Returns the row count, which check_properties needs: the stock O19
    default casemgmt.note.password.enabled=true says nothing on its
    own, so the property is only worth reporting when NO note is
    actually locked.
    """
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    # Upstream gates access with locked and a literal password comparison;
    # the note itself is ordinary text. Unlocked rows can retain a placeholder
    # password such as 'NULL'. Conversely, 'NULL' is a valid literal password
    # on a locked row, and a locked row with a missing password is inconsistent
    # protection state, not permission to expose it.
    locked_notes = 0
    if "casemgmt_note" in tables:
        locked_notes = count_live(
            "casemgmt_note", "locked = '1'")
    if locked_notes:
        findings.append(finding(
            "B4-encrypted-notes", BLOCKER,
            "{0} locked casemgmt note(s)"
            .format(locked_notes),
            "CARLOS cannot lock a note: it has no note password or unlock "
            "step, and most chart screens show the text of these notes to "
            "everyone who can read the patient's notes (OSCAR hid it "
            "behind the note's password). The import copies each note, its "
            "locked flag and its old password unchanged. The password is "
            "plain text in the source and CARLOS never reads it. Accept "
            "only after the clinic has agreed that, from cutover, staff "
            "who can read these charts can read these notes. The notes are "
            "not encrypted, so none is lost. A password value alone does "
            "not establish encryption.",
            accept=LOCKED_NOTES_ACCEPT, data={"locked_notes": locked_notes}))
    return locked_notes


# Reviewed chart maps only. Rourke 2017 also requires a separate check
# on its shared answer table.
CHART_PARENTS = frozenset((
    "form2minwalk", "formadfv2", "formalpha", "formannual", "formannualv2", "formbcar",
    "formbcar2007", "formbcar2012", "formbcbirthsummo", "formbcbirthsummo2008",
    "formbcclientchartchecklist", "formbchp", "formbcinr", "formbcnewborn", "formbcnewborn2008",
    "formbpmh", "formcesd", "formcaregiver", "formconsult", "formcostquestionnaire",
    "formcounseling", "formfalls", "formgripstrength", "formgrowth0_36", "formgrowthchart",
    "formhomefalls", "formimmunallergy", "formintakeinfo", "forminternetaccess", "formlabreq",
    "formlabreq07", "formlabreq10", "formlatelifefdidisability", "formlatelifefdifunction",
    "formmmse", "formmentalhealth", "formmentalhealthform1", "formmentalhealthform14",
    "formmentalhealthform42", "formpalliativecare", "formperimenopausal", "formpositionhazard",
    "formrhimmuneglobulin", "formrourke", "formrourke2006", "formrourke2017",
    "formsf36", "formsf36caregiver",
    "formsatisfactionscale", "formselfadministered", "formselfassessment", "formselfefficacy",
    "formselfmanagement", "formtreatmentpref", "formvtform", "formchf", "wcb",
))
CHART_FIELDS = frozenset(("id", "demographic_no", "formcreated", "formedited"))


def chart_history_columns(table, columns):
    """The source fields deciding whether a mapped visit may appear on a chart."""
    name = table.lower()
    if name not in CHART_PARENTS:
        return ()
    fields = dict((c.lower(), c) for c in columns)
    keys = ("archived", "chart_type") if name == "formgrowth0_36" else ("archived",)
    return tuple(fields[k] for k in keys if k in fields)


def unsupported_form_history(names, columns, copied, count):
    """Use the same status policy before archive sign-off, copying and verification."""
    parents = {n.lower() for n in copied if n.lower().startswith("form") or n.lower() == "wcb"}
    problems = []
    for table in sorted(names):
        name = table.lower()
        if name not in parents and name != "formrourke2020":
            continue
        fields = {field.lower() for field in columns.get(table, {})}
        history = chart_history_columns(name, fields)
        if (history or name == "formrourke2020") and not CHART_FIELDS <= fields and count(table):
            problems.append("{0}: missing required chart history columns.".format(table))
            continue
        if "chart_type" in history and count(
                table, "`chart_type` IS NULL OR BINARY `chart_type` NOT IN ('WHO','CDC')"):
            problems.append("{0}: the growth chart type must be WHO or CDC.".format(table))
        if "archived" not in fields:
            continue
        if history or name == "formrourke2020":
            if count(table, "`archived` IS NULL OR BINARY `archived` NOT IN ('0','1')"):
                problems.append(
                    "{0}: the archive status must be exactly 0 or 1. Keep the complete "
                    "source and review unknown values before migration.".format(table))
        elif CHART_FIELDS <= fields and count(table, "NOT (BINARY `archived` <=> BINARY '0')"):
            problems.append(
                "{0}: the imported layout cannot separate archived forms from active records. "
                "Keep the complete source.".format(table))
    return problems


def check_unknown_tables(c):
    """B2: tables the manifest has never heard of, and their row counts."""
    count = c.count
    findings = c.findings
    tables = c.tables
    # --- B2: tables the manifest does not know ---------------------------
    unknown = sorted(t for t in tables if t not in KNOWN_TABLES)
    unknown_with_rows = {}
    for t in unknown:
        n = count(t)
        if n == 0:
            continue
        unknown_with_rows[t] = n
    if unknown_with_rows:
        findings.append(finding(
            "B2-unknown-tables", BLOCKER,
            "{0} table(s) not classified by manifest {1}"
            .format(len(unknown_with_rows), SCHEMA_MAP_VERSION),
            "Vendor-fork or unpatched-legacy tables holding rows. They are "
            "never migrated silently: classify them in the manifest, or "
            "accept archive-by-default.",
            accept="unknown-as-archive", data=unknown_with_rows))


def check_patient_data_in_absent_tables(c):
    """B1: patient data in tables CARLOS does not have."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    # --- B1: patient data in tables CARLOS does not have ------------------
    patient_rows = {}
    for t in PATIENT_DATA_TABLES:
        if t not in tables:
            continue
        n = count_live(t)
        if n > 0:
            patient_rows[t] = n
    if patient_rows:
        findings.append(finding(
            "B1-patient-data", BLOCKER,
            "patient data in {0} table(s) that do not exist in CARLOS"
            .format(len(patient_rows)),
            "These records become ARCHIVE-ONLY after migration (o19_archive "
            "schema + CSV export) - the forms/modules were removed from "
            "CARLOS. The clinic must sign this off.",
            accept="archived-forms", data=patient_rows))


def check_preserved_class_rows(c):
    """Row counts for the archive-, drop- and OLIS-class tables.

    Advisory rather than blocking: none of these rows is lost -- they are
    preserved in o19_archive and as import_archived_ twins -- but the
    operator should know what will not be live afterwards."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    # --- archive-class config/log tables with rows (advisory) -------------
    archive_rows = {}
    olis_rows = {}
    drop_rows = {}
    for t, cls in KNOWN_TABLES.items():
        if t in PATIENT_DATA_TABLES or t not in tables:
            continue
        # drop-class tables are preserved rather than migrated (the
        # import copies each to o19_archive and to an import_archived_
        # twin, and verifies both by count), so a non-empty one is an
        # advisory rather than a loss — but it still has to be COUNTED
        # here: the OLIS nomenclature tables are drop-class, and an OLIS
        # clinic that never wrote a preference row would otherwise raise
        # no blocker at all
        if cls not in ("archive", "drop"):
            continue
        n = count_live(t)
        if n > 0:
            if t.upper().startswith("OLIS"):
                olis_rows[t] = n
            elif cls == "drop":
                drop_rows[t] = n
            else:
                archive_rows[t] = n
    if drop_rows:
        findings.append(finding(
            "drop-tables-with-rows", ADVISORY,
            "{0} table(s) of removed modules hold rows CARLOS has no home "
            "for".format(len(drop_rows)),
            "These are infrastructure of modules CARLOS removed "
            "(Integrator caches, sharing policy, ministry reference "
            "reloads). Nothing in CARLOS reads them, so they are not "
            "migrated -- but they are not deleted either: the import "
            "preserves each one at o19_archive.<table> and at "
            "<target>.import_archived_<table>, and verifies both by row "
            "count. Review the list before migrating.", data=drop_rows))
    if archive_rows:
        findings.append(finding(
            "archive-config", ADVISORY,
            "{0} removed-module config/log table(s) are preserved rather "
            "than migrated".format(len(archive_rows)),
            "CARLOS has no table to copy these into. The import keeps "
            "each at o19_archive.<table> and at "
            "<target>.import_archived_<table>.", data=archive_rows))
    if olis_rows:
        findings.append(finding(
            "olis-in-use", BLOCKER,
            "OLIS was configured on this system",
            "The OLIS module does not exist in CARLOS: lab querying via OLIS "
            "stops working at cutover. Tell the clinic before migrating.",
            accept="olis-gone", data=olis_rows))


def check_dropped_column_data(c):
    """B3: data sitting in columns CARLOS removed."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    # --- B3: data in columns CARLOS dropped -------------------------------
    b3_hits = {}
    for t, cols in B3_FLAGGED_COLUMNS.items():
        if t not in tables:
            continue
        live = c.columns.get(tables[t], ())
        if not live:
            c.query_errors[t + " column inventory"] = (
                "No columns visible for this listed base table.")
            continue
        present = set(name.lower() for name in live)
        for col, predicate in cols.items():
            if col.lower() not in present:
                continue
            n = count_live(t, predicate)
            if n > 0:
                b3_hits["{0}.{1}".format(t, col)] = n
    if b3_hits:
        findings.append(finding(
            "B3-dropped-columns", BLOCKER,
            "data in {0} column(s) CARLOS removed".format(len(b3_hits)),
            "The clinic actively used a workflow whose column CARLOS "
            "does not have. No value is lost: each one is preserved on "
            "the live table as import_archived_<column>, with the source "
            "type and every row's value, and captured to an o19_archive "
            "shadow table as well. What stops is the workflow, not the "
            "data -- review it with the clinic before migrating.",
            accept="dropped-columns", data=b3_hits))


def check_required_tables(c):
    """Tables the import cannot run without.

    CARLOS's privilege check is exact-match, deny-by-default and counts
    only secUserRole rows with activeyn = 1; the importer reconciles the
    role matrix, so the findings from here on tell the clinic what the
    import will do rather than block it."""
    findings = c.findings
    known_live_lower = c.known_live_lower
    # --- roles, privileges and CARLOS-required data (M8) -----------------
    # two blockers the importer refuses on as well, then advisories
    # CARLOS's privilege check is exact-match, deny-by-default and counts
    # only secUserRole rows with activeyn = 1; the importer reconciles the
    # role matrix, so these findings tell the clinic what the import will
    # do rather than block it.
    # --- tables the import cannot run without -----------------------------
    missing_required = [t for t in REQUIRED_TABLES
                        if t.lower() not in known_live_lower]
    if missing_required:
        findings.append(finding(
            "required-tables-missing", BLOCKER,
            "{0} table(s) the import requires are absent".format(
                len(missing_required)),
            "The ETL refuses a dump without them, before writing — but "
            "only at P4, after the pre-import snapshot and the full "
            "staging restore. Re-take the dump without --ignore-table. "
            "No --accept flag exists for this.",
            data=dict((t, "absent") for t in missing_required)))


def check_digital_signatures(c):
    """Validate the one OSCAR patient sentinel without coercing any data.

    The target's generated FK projects -1 to NULL. Every other stored
    demographicId must still name a patient. The generic ETL can coerce a
    source NULL in a NOT NULL column and an unknown enum member, so refuse
    both before the copy rather than treating its transformed parity as
    evidence that the original value survived.
    """
    if "DigitalSignature" not in c.tables:
        return
    if "demographic" not in c.tables:
        c.findings.append(finding(
            "signature-patients-unavailable", BLOCKER,
            "digital signatures cannot be checked without demographic",
            "Restore the complete source dump; no --accept flag exists."))
        return
    count = c.count_live
    if count("demographic", "`demographic_no` = -1"):
        c.findings.append(finding(
            "signature-sentinel-ambiguous", BLOCKER,
            "source demographic -1 exists",
            "The -1 signature sentinel would also name a real patient. "
            "Resolve this ambiguity in the source; no --accept flag exists."))
    nulls = count("DigitalSignature", "`demographicId` IS NULL")
    if nulls:
        c.findings.append(finding(
            "signature-null-patient", BLOCKER,
            "{0} signature(s) have a NULL demographicId".format(nulls),
            "The target requires the original value; a generic NULL-to-zero "
            "conversion would change it. No --accept flag exists."))
    invalid = count("DigitalSignature", "`demographicId` <> -1 AND NOT "
                    "EXISTS (SELECT 1 FROM `{0}` p WHERE p.`demographic_no` "
                    "= `{1}`.`demographicId`)".format(
                        c.tables["demographic"], c.tables["DigitalSignature"]))
    if invalid:
        c.findings.append(finding(
            "signature-invalid-patient", BLOCKER,
            "{0} signature(s) have an invalid patient reference".format(invalid),
            "Only -1 denotes an unassigned signature. Every other value "
            "must reference a demographic row; no --accept flag exists."))
    unassigned = count("DigitalSignature", "`demographicId` = -1")
    if unassigned:
        c.findings.append(finding(
            "signature-unassigned", ADVISORY,
            "{0} unassigned signature(s) use demographicId -1".format(unassigned),
            "The import preserves -1 and the signature bytes unchanged. "
            "Clinical references must be reviewed before cutover."))
    # Early OSCAR 19 builds have no ModuleType. Later builds do, and the
    # values must fit the target enum exactly. Never mistake an SQL error
    # or a missing privilege for an absent column.
    try:
        columns = c.query(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE "
            "TABLE_SCHEMA = {0} AND TABLE_NAME = '{1}' AND "
            "LOWER(COLUMN_NAME) = 'moduletype'".format(
                c.schema_expr, c.tables["DigitalSignature"].replace("'", "''")))
    except Exception as exc:
        c.query_errors["DigitalSignature.ModuleType metadata"] = str(exc)
        return
    if columns:
        bad_types = count("DigitalSignature",
                          "`ModuleType` IS NOT NULL AND BINARY `ModuleType` "
                          "NOT IN (BINARY 'CONSULTATION', BINARY 'E_FORM', "
                          "BINARY 'PRESCRIPTION')")
        if bad_types:
            c.findings.append(finding(
                "signature-module-type", BLOCKER,
                "{0} signature(s) have an unsupported ModuleType".format(bad_types),
                "An unknown value would be silently converted to NULL. "
                "Resolve it in the source; no --accept flag exists."))


def live_column_inventory(c):
    """Read the source once for optional, unknown and unsafe columns:
    {table: {column: {"column_type": COLUMN_TYPE, "charset":
    CHARACTER_SET_NAME or None, "nullable": IS_NULLABLE = 'YES' or
    None}}}, the shape o19etl.introspect_columns gives the same three
    facts. Read as names everywhere but the adaptive rule, which needs the
    declaration (adaptive_type_refusal, adaptive_value_refusal): a server
    answering without the type leaves it '' and no column is taken as
    adaptive, one answering without the character set leaves it None,
    which that rule counts at four bytes a stored byte, and one answering
    without the nullability leaves it None, which it reads as nullable."""
    try:
        rows = c.query(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, "
            "IFNULL(CHARACTER_SET_NAME, ''), IS_NULLABLE "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = {0}".format(c.schema_expr))
    except Exception as exc:
        text = str(exc).strip()
        c.query_errors["information_schema.COLUMNS"] = (
            text.splitlines()[-1] if text else "metadata read failed")
        return {}
    # COLUMNS includes views. Match the BASE TABLE spelling exactly on
    # servers that permit a table and a view differing only by case.
    tables = set(c.live_names)
    columns = {}
    for row in rows:
        if len(row) in (2, 3, 4, 5) and row[0] in tables and row[1]:
            nullable = (str(row[4]).upper() if len(row) > 4 else "")
            columns.setdefault(row[0], {})[row[1]] = {
                "column_type": (row[2] if len(row) > 2 else "") or "",
                "charset": (row[3] if len(row) > 3 else "") or None,
                "nullable": {"YES": True, "NO": False}.get(nullable)}
    return columns


def check_identifier_class(c):
    """Table AND column names outside the identifier class the ETL
    accepts.

    The import refuses [^A-Za-z0-9_$] before its first write and no flag
    clears it, so counting such a name as merely "unknown, acknowledge
    it" would send the operator to a refusal the sign-off cannot reach.

    o19etl.unsafe_identifiers applies the same regex to every COLUMN as
    well, and o19etl.py:2617 die()s on the result at the top of run_etl
    (P4) — after the pre-import snapshot and the full staging restore.
    Columns were never scanned here, although nothing structural stopped
    it: the character-class test needs only
    information_schema.COLUMNS, not the schema manifest that
    check_unknown_columns waits for. Measured on MariaDB 10.11:
    `vendorlabs`.`result-value` gave verdict `go`, exit 0 and no
    identifier finding, while o19etl.unsafe_identifiers over the same
    schema returned ['vendorlabs.result-value']."""
    findings = c.findings
    live_names = c.live_names
    # --- identifier class -------------------------------------------------
    # the ETL refuses any table or column name outside [A-Za-z0-9_$]
    # before its first write, and no flag clears it; an assessment that
    # counts such a table and calls it "unknown, acknowledge it" sends the
    # operator to a refusal the sign-off cannot reach
    odd_names = sorted(n for n in live_names if not IDENTIFIER_RE.match(n))
    odd = dict((n, "outside [A-Za-z0-9_$]") for n in odd_names)
    for table, columns in c.columns.items():
        if table in odd:
            continue
        for col in columns:
            if not IDENTIFIER_RE.match(col):
                odd[table + "." + col] = "outside [A-Za-z0-9_$]"
    if odd:
        findings.append(finding(
            "identifier-class", BLOCKER,
            "{0} table/column name(s) outside the identifier class the "
            "import accepts".format(len(odd)),
            "Not an OSCAR 19 clinic schema as shipped. Rename them in the "
            "source and re-export. No --accept flag exists for this.",
            data=odd))


def check_views(c):
    """A view anywhere in the clinic schema aborts the staging restore.

    mysqldump writes every view with a `/*!50013 DEFINER=... */` clause,
    and P1 restores as a throwaway account scoped to the staging schema
    with deliberately no SUPER (see grant_staging_account: there is no
    fallback on purpose). Creating a view with a foreign DEFINER needs
    SUPER or SET USER, so the restore dies with ERROR 1227 -- measured
    on MariaDB 10.11 against a dump taken with the documented command.

    The tool had anticipated this for TRIGGERS only, so P1's own remedy
    named `--skip-triggers`, `--set-gtid-purged=OFF` and "no
    --databases" -- all three already true of the documented recipe, and
    none of which strips a view's DEFINER. There is no mysqldump flag
    that does.

    The remedy is to leave the views out, which costs the import
    nothing: it migrates base tables only (`base_table_names` and the
    ETL's introspection both filter TABLE_TYPE='BASE TABLE'), so a view
    would be ignored even if it restored. `--ignore-table` accepts a
    view, and the check names the exact flags because it knows the
    names."""
    query = c.query
    schema_expr = c.schema_expr
    try:
        rows = query(
            "SELECT TABLE_NAME FROM information_schema.VIEWS "
            "WHERE TABLE_SCHEMA = {0} ORDER BY TABLE_NAME"
            .format(schema_expr))
    except Exception as exc:                               # noqa: BLE001
        # a failure must not read as "no views": it is a check that could
        # not run, which report_query_diagnostics turns into a no-go
        text = str(exc).strip()
        c.query_errors["information_schema.VIEWS"] = (
            text.splitlines()[-1] if text else "")
        return
    names = [r[0] for r in rows if r and r[0]]
    if not names:
        return
    c.findings.append(finding(
        VIEWS_FINDING, BLOCKER,
        "{0} view(s) in the schema; a dump carrying one fails the "
        "staging restore".format(len(names)),
        "mysqldump writes each view with a DEFINER clause, and the "
        "import restores as an account scoped to the staging schema "
        "with no SUPER: the restore stops at ERROR 1227, after the "
        "pre-import snapshot has been taken. No --accept clears it and "
        "no mysqldump flag strips a DEFINER. Leave the views out of the "
        "dump -- the import migrates base tables only, so nothing is "
        "lost: " + " ".join(ignore_table_flags(names)),
        data=names))


#: a view name that needs no shell quoting in the copy-paste recipe
PLAIN_IDENTIFIER_RE = re.compile(r"\A[A-Za-z0-9_]+\Z")


def ignore_table_flags(names):
    """The mysqldump flags that leave `names` out of the dump.

    `<db>` rather than the real schema name: it is the same placeholder
    the bundling recipe uses on the line these flags are appended to.

    These flags are printed for an operator to COPY INTO A SHELL, and a
    view name is an arbitrary MySQL identifier read off the clinic's own
    database -- backquoted, it may hold a space, a quote, a `$` or a
    `;`. Anything but a plain identifier is single-quoted, so a hostile
    or merely awkward name becomes one argument instead of a second
    command."""
    flags = []
    for n in names:
        flag = "--ignore-table=<db>.{0}".format(n)
        flags.append(flag if PLAIN_IDENTIFIER_RE.match(n)
                     else shlex.quote(flag))
    return flags


def check_facility_and_clinic(c):
    """The two rows CARLOS cannot log anyone in without.

    A missing table counts as zero rows -- the importer refuses both. A
    count that FAILED is not zero rows: the query-errors blocker already
    covers that, so the row-count blocker is not raised on top of it."""
    query = c.query
    findings = c.findings
    tables = c.tables
    query_errors = c.query_errors
    absent_objects = c.absent_objects
    # a missing table counts as zero rows: the importer refuses both. A
    # count that FAILED is not zero rows — the query-errors blocker
    # already covers it, so the row-count blocker is not raised on top
    n = (_count(query, tables["Facility"], "disabled = 0")
         if "Facility" in tables else 0)
    if isinstance(n, tuple):
        if _absent_object(n[1]):
            # NOT patch-level variance to be waved through. The count
            # only runs when the TABLE is present, so an absent-object
            # error means `disabled` itself is gone -- and
            # o19etl.etl_precheck_problems refuses exactly that
            # ("a patch level older than the import supports"), inside
            # run_etl at P4, with no --accept. Routing it to the INFO
            # lane also short-circuited the `elif n == 0` arm below, so a
            # Facility that was BOTH column-less and empty verdicted
            # `go` twice over.
            findings.append(finding(
                "facility-no-disabled-column", BLOCKER,
                "the Facility table has no `disabled` column",
                "A patch level older than the import supports. The ETL "
                "refuses the dump at P4 — after the pre-import snapshot "
                "and the full staging restore — and nothing here can "
                "tell whether a Facility is enabled either. Re-export "
                "from a patch level that carries the column. No "
                "--accept flag exists for this.",
                data={"Facility [disabled = 0]": n[1]}))
        else:
            query_errors["Facility [disabled = 0]"] = n[1]
    elif n == 0:
        findings.append(finding(
            "facility-none-enabled", BLOCKER,
            "no enabled Facility row" if "Facility" in tables
            else "no Facility table",
            "CARLOS cannot log anyone in without an enabled Facility; "
            "the import refuses the dump before writing. Enable a "
            "Facility in the source and re-export. No --accept flag "
            "exists for this."))
    n = _count(query, tables["clinic"]) if "clinic" in tables else 0
    if isinstance(n, tuple):
        if _absent_object(n[1]):
            absent_objects["clinic"] = n[1]
        else:
            query_errors["clinic"] = n[1]
    elif n == 0:
        findings.append(finding(
            "clinic-missing", BLOCKER,
            "the clinic table is empty" if "clinic" in tables
            else "no clinic table",
            "Letterheads, requisitions and consultations dereference the "
            "clinic row; the import refuses the dump before writing. No "
            "--accept flag exists for this."))


def check_roles_and_assignments(c):
    """Clinic-custom roles, and the assignments that will not grant."""
    query = c.query
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    query_errors = c.query_errors
    if "secRole" in tables:
        custom = []
        # compared like the column's collation and like the importer
        stock = set(r.lower() for r in STOCK_ROLE_NAMES)
        try:
            for row in query("SELECT role_name FROM {0} ORDER BY role_name"
                             .format(_ident(tables["secRole"]))):
                if row and row[0] and row[0].lower() not in stock:
                    custom.append(row[0])
        except Exception as exc:
            text = str(exc).strip()
            query_errors["secRole [role list]"] = (
                text.splitlines()[-1] if text else "")
        if custom:
            findings.append(finding(
                "roles-custom", ADVISORY,
                "{0} clinic-custom role(s) not in the CARLOS role catalogue"
                .format(len(custom)),
                "Their O19 grants are carried. Roles holding at least one "
                "grant get the CARLOS-era privileges (fax, email, pharmacy "
                "edit, ...) of the closest stock role, reported for review "
                "(--role-template overrides the choice); a role granting "
                "nothing is left as it is. A stock role the clinic "
                "renamed appears here too and keeps its grants.",
                data={"roles": custom}))
    if "secUserRole" in tables:
        n = count_live("secUserRole", "activeyn IS NULL")
        if n:
            will = 0
            if "provider" in tables and "security" in tables:
                # exactly the rows the import activates
                will = count_live(
                    "secUserRole",
                    "activeyn IS NULL AND LOWER(role_name) <> 'admin' AND "
                    "provider_no IN (SELECT provider_no FROM {0}) AND "
                    "provider_no IN (SELECT provider_no FROM {1} WHERE "
                    "status = '1')".format(_ident(tables["security"]),
                                           _ident(tables["provider"])))
            findings.append(finding(
                "roles-activeyn-null", ADVISORY,
                "{0} role assignment(s) have activeyn NULL".format(n),
                "CARLOS counts only activeyn = 1; the import sets it to 1 "
                "for {0} of them (non-admin roles of live accounts) and "
                "leaves {1} as they are (admin assignments, accounts "
                "without a login, inactive providers); all listed in "
                "roles-details.txt.".format(will, max(n - will, 0))))
        if "provider" in tables and "security" in tables:
            # the import's P7 advisory after the activeyn-NULL rows of
            # live accounts have been activated: an active provider WITH
            # a login, no active role and no NULL row the import will
            # activate (those are counted in roles-activeyn-null)
            n = count_live(
                "provider",
                "status = '1' AND provider_no IN (SELECT provider_no FROM "
                "{1}) AND provider_no NOT IN (SELECT provider_no FROM {0} "
                "WHERE activeyn = 1 OR (activeyn IS NULL AND "
                "LOWER(role_name) <> 'admin'))".format(
                    _ident(tables["secUserRole"]),
                    _ident(tables["security"])))
            if n:
                findings.append(finding(
                    "roles-providers-without-active-role", ADVISORY,
                    "{0} active account(s) will hold no active role after "
                    "import".format(n),
                    "They can log in but reach nothing until a role is "
                    "assigned in Administration (a NULL admin assignment "
                    "is deliberately not activated by the import)."))


def check_expired_logins(c):
    """Accounts whose password expiry has already passed."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    if "security" in tables:
        n = count_live("security", "b_ExpireSet = 1 AND (date_ExpireDate IS "
                                   "NULL OR date_ExpireDate < NOW())")
        if n:
            findings.append(finding(
                "security-locked", ADVISORY,
                "{0} login(s) will be refused after import (expired)"
                .format(n),
                "b_ExpireSet with a past or missing expiry makes CARLOS "
                "refuse the login; the import leaves the rows as they are "
                "and lists them - extend or clear the expiry before "
                "go-live."))


# CARLOS's login accepts exactly this user-name shape (its Java class:
# `Pattern.matches("[a-zA-Z0-9]{1,30}", userName)`); anything else is
# refused as "Invalid Username" before the password is looked at. OSCAR
# 19 has no such rule. Standalone copy of carlos_ctl.o19etl
# .LOGIN_NAME_PATTERN (this file imports nothing from the package); the
# unit tests pin the two together.
LOGIN_NAME_PATTERN = "^[a-zA-Z0-9]{1,30}$"


def check_login_names(c):
    """Accounts whose user name CARLOS's login will refuse outright."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    if "security" in tables:
        # BINARY so a case-insensitive collation is not what decides
        # it; the pattern is case-insensitive by construction anyway
        n = count_live("security", "BINARY user_name NOT REGEXP '{0}'"
                       .format(LOGIN_NAME_PATTERN))
        if n:
            findings.append(finding(
                "security-login-name", ADVISORY,
                "{0} login(s) will be refused after import (user name "
                "outside CARLOS's letters-and-digits rule)".format(n),
                "CARLOS accepts a login name of 1 to 30 letters or digits "
                "and nothing else; OSCAR 19 allowed '.', '_', '@' and "
                "'-'. The import copies the names as they are and lists "
                "them in roles-details.txt - rename those accounts in "
                "Administration > Security before go-live."))


def check_prevention_types(c):
    """Prevention type codes CARLOS cannot render."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    if "preventions" in tables and LEGACY_PREVENTION_TYPES:
        legacy = ", ".join("'{0}'".format(_sql_literal(t))
                           for t in LEGACY_PREVENTION_TYPES)
        # BINARY: legacy 'dTaP' must not count the valid 'DTaP' rows
        n = count_live("preventions",
                       "BINARY prevention_type IN ({0})".format(legacy))
        if n:
            per_code = []
            for code in LEGACY_PREVENTION_TYPES:
                count = count_live("preventions",
                                   "BINARY prevention_type = '{0}'".format(_sql_literal(code)))
                if count:
                    per_code.append("{0} ({1})".format(code, count))
            findings.append(finding(
                "prevention-legacy-types", ADVISORY,
                "{0} prevention(s) use legacy type codes".format(n),
                "CARLOS renders Health Canada codes (Flu -> Inf, VZ -> Var, "
                "...); the import normalises the codes it knows (exact, "
                "case-sensitive match) and reports every other code it "
                "cannot render, which stays as it is for review. Counts by code: "
                + ", ".join(per_code)))


#: an absent value in check_appointment_statuses' rows (HEX never
#: produces it, and a CAST to CHAR of a number never does either)
_STATUS_NULL = "-"


def _status_value(raw, numeric):
    """One column of an appointment_status row as the manifest's stock
    rows hold it: None for NULL, an int for a numeric column, otherwise
    the text decoded from the HEX the query returned."""
    if raw is None or raw == _STATUS_NULL or raw == "NULL":
        return None
    if numeric:
        try:
            return int(raw)
        except ValueError:
            return raw
    try:
        return bytearray.fromhex(raw).decode("utf-8", "replace")
    except ValueError:
        return raw


def check_appointment_statuses(c):
    """Appointment status codes whose meaning needs a decision.

    The import lets the clinic's own status names, colours and settings
    win over CARLOS's placeholder rows wherever the clinic's row is not a
    stock OSCAR row (carlos issue #6479). Two cases are not a matter of
    labels and are stopped here:

    * a code CARLOS adds to the OSCAR 19 set (`f`, `h`) holding the
      clinic's own values: CARLOS gives `h` a fixed meaning (Confirmed,
      followed by Here), and the clinic's appointments carry its own;
    * a code that differs from a CARLOS code only by letter case: the
      codes are compared exactly, so it is carried as a status of its
      own beside CARLOS's.

    Acknowledged with --accept appointment-status-codes: the import then
    carries the clinic's rows as described."""
    findings = c.findings
    tables = c.tables
    rules = APPOINTMENT_STATUS_RULES or {}
    columns = list(rules.get("columns") or [])
    if "appointment_status" not in tables or not columns:
        return
    live = tables["appointment_status"]
    try:
        present = set(r[0].lower() for r in c.query(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE "
            "TABLE_SCHEMA = {0} AND TABLE_NAME = '{1}'".format(
                c.schema_expr, live.replace("'", "''"))) if r)
    except Exception as exc:
        c.query_errors["appointment_status [columns]"] = (
            str(exc).strip().splitlines() or [""])[-1]
        return
    stock = [list(r) for r in rules.get("stock") or []]
    numeric = [any(isinstance(r[i], int) for r in stock)
               for i in range(len(columns))]
    if columns[0].lower() not in present:
        return
    # a column this patch level lacks holds no clinic value: it is left
    # out of the comparison, as the import leaves it out
    # (o19etl.stock_match_predicate)
    kept = [i for i, col in enumerate(columns) if col.lower() in present]
    exprs = []
    for i in kept:
        col, num = columns[i], numeric[i]
        if num:
            exprs.append("IFNULL(CAST({0} AS CHAR), '{1}')".format(
                _ident(col), _STATUS_NULL))
        else:
            exprs.append("IFNULL(HEX(CONVERT({0} USING utf8mb4)), '{1}')"
                         .format(_ident(col), _STATUS_NULL))
    try:
        rows = c.query("SELECT {0} FROM {1}".format(", ".join(exprs),
                                                     _ident(live)))
    except Exception as exc:
        c.query_errors["appointment_status [codes]"] = (
            str(exc).strip().splitlines() or [""])[-1]
        return
    stock_set = set(tuple(r[i] for i in kept) for r in stock)
    carlos = list(rules.get("carlos") or [])
    added = set(rules.get("carlos_added") or [])
    named_at = kept.index(1) if 1 in kept else None
    own, variants = [], []
    for row in rows:
        if not row or len(row) < len(kept):
            continue
        values = [_status_value(v, numeric[i]) for v, i in zip(row, kept)]
        code = values[0]
        if code is None:
            continue
        name = values[named_at] if named_at is not None else None
        if code in added and tuple(values) not in stock_set:
            own.append({"code": code, "description": name})
        elif code not in carlos:
            twins = [x for x in carlos if x.lower() == code.lower()]
            if twins:
                variants.append({"code": code, "description": name,
                                 "carlos_code": twins[0]})
    if not own and not variants:
        return
    named = ["'{0}' ({1})".format(x["code"], x["description"] or "")
             for x in own + variants]
    findings.append(finding(
        "appointment-status-codes", BLOCKER,
        "{0} appointment status code(s) need a decision: {1}".format(
            len(named), ", ".join(named)),
        "The import keeps the clinic's own status names, colours and "
        "settings because appointments can carry a status code. "
        "These codes are not just labels. CARLOS adds `f` (Customized 6) "
        "and `h` (Confirmed, which the schedule follows with `H`, Here) "
        "to the OSCAR 19 set; a clinic row on one of them with its own "
        "values keeps the clinic's meaning, and CARLOS's is gone for "
        "this clinic. A code that differs from a CARLOS code only by "
        "letter case is compared exactly and carried as a status of its "
        "own beside CARLOS's. Accept with --accept "
        "appointment-status-codes, or recode those appointments in "
        "OSCAR 19 and export again.",
        accept=APPOINTMENT_STATUS_ACCEPT,
        data={"carlos_added": own, "case_variants": variants}))


def check_rich_text_letter(c):
    """The Rich Text Letter eform, which the roles step modernises."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    if "eform" in tables:
        n = count_live(
            "eform",
            "form_html LIKE '%<title>Rich Text Letter</title>%' AND "
            "(form_name <> 'Rich Text Letter' OR form_html NOT LIKE "
            "'%RTL 2026.3.0%')")
        if n:
            findings.append(finding(
                "rtl-legacy-form", ADVISORY,
                "{0} legacy Rich Text Letter form(s)".format(n),
                "The O19 form carries a raw-SQL sink and pre-CARLOS routes. "
                "The import brings the stock row (named 'Rich Text Letter', "
                "subject starting 'Rich Text Letter Generator') to "
                "2026.3.0 (a disabled one stays disabled), disables other "
                "RTL-titled copies, seeds a new ENABLED form when no stock "
                "row exists, and reports a row whose subject was edited "
                "for hand review."))


def check_removed_module_properties(c):
    """Property keys belonging to modules CARLOS removed."""
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    if "property" in tables:
        removed = {}
        for prefix in DROPPED_PROP_PREFIXES:
            n = count_live("property", "name LIKE '{0}'".format(
                _like_prefix(prefix)))
            if n:
                removed[prefix] = n
        # exact-named keys as well as prefixes: the props overlay drops
        # most removed-module keys by prefix, but a good number by exact
        # name (KEYS entries), and the import prunes BOTH — counting only
        # the prefixes understated what the operator is about to lose.
        # Chunked because a clinic property table is queried through the
        # batch client and this list is long.
        for chunk in _chunks(DROPPED_PROP_KEYS, 200):
            # count_live() already files a failed count into the
            # query-errors blocker and returns 0, exactly as it does for
            # the prefix counts above — a tuple never reaches here, and
            # storing one would make the sum() below raise instead
            n = count_live("property", "name IN ({0})".format(
                ", ".join("'{0}'".format(_sql_literal(k)) for k in chunk)))
            if n:
                removed["(exact keys)"] = removed.get("(exact keys)", 0) + n
        if removed:
            findings.append(finding(
                "property-removed-module-keys", ADVISORY,
                "{0} property-table row(s) belong to removed modules"
                .format(sum(removed.values())),
                "Keys of modules CARLOS removed (Integrator, MyOSCAR, OLIS, "
                "...) in the property table; the import prunes them.",
                data=removed))


def check_indicator_templates(c):
    """Dashboard indicators whose drill-down SQL names a dropped table."""
    query = c.query
    findings = c.findings
    tables = c.tables
    query_errors = c.query_errors
    if "indicatorTemplate" in tables:
        dropped_tables = sorted(t for t, c in KNOWN_TABLES.items()
                                if c in ("archive", "drop"))
        hits = {}
        try:
            for row in query("SELECT id, name, template FROM {0}".format(
                    _ident(tables["indicatorTemplate"]))):
                if len(row) < 3:
                    continue
                refs = dropped_table_references(row[2], dropped_tables)
                if refs:
                    hits["{0} (id {1})".format(row[1] or "?", row[0])] = \
                        ", ".join(refs)
        except Exception as exc:
            text = str(exc).strip()
            query_errors["indicatorTemplate [scan]"] = (
                text.splitlines()[-1] if text else "")
        if hits:
            findings.append(finding(
                "indicator-templates-dropped-refs", ADVISORY,
                "{0} dashboard indicator(s) query tables CARLOS removed"
                .format(len(hits)),
                "Their drill-down SQL names archived/dropped tables and "
                "will fail at run time; retire or rewrite them.",
                data=hits))


def check_properties(c, properties, locked_notes):
    """The checks driven by the clinic's oscar.properties."""
    findings = c.findings
    # --- properties-driven checks ----------------------------------------
    if properties is not None:
        # B5: LDAP authentication
        if properties.get("ldap.enabled", "").lower() in ("true", "yes", "on"):
            findings.append(finding(
                "B5-ldap", BLOCKER,
                "LDAP authentication is enabled",
                "CARLOS has no LDAP authentication: staff could not log in "
                "after cutover. Provision local credentials first. No "
                "--accept flag exists for this."))
        # B4: locked casemgmt notes — judged on the rows, not on
        # the property: casemgmt.note.password.enabled=true is the stock
        # O19 default and says nothing about whether a note was ever locked
        if properties.get("casemgmt.note.password.enabled", "") \
                .lower() in ("true", "yes", "on") and not locked_notes:
            findings.append(finding(
                "notes-password-enabled", ADVISORY,
                "casemgmt.note.password.enabled is set (the stock O19 "
                "default) but no note is locked",
                "No locked notes were found. The props phase drops this "
                "OSCAR setting because CARLOS does not use it."))
        dropped = {}
        exact = set(DROPPED_PROP_KEYS)
        for key in sorted(properties):
            if key.startswith("ldap."):
                continue
            for prefix in DROPPED_PROP_PREFIXES:
                if key.startswith(prefix):
                    dropped.setdefault(prefix, []).append(key)
                    break
            else:
                # not prefix-classified: the overlay may still drop it by
                # exact name, and the props phase itemises it either way
                if key in exact:
                    dropped.setdefault("(exact keys)", []).append(key)
        if dropped:
            findings.append(finding(
                "dropped-properties", ADVISORY,
                "{0} configured key(s) belong to removed modules"
                .format(sum(len(v) for v in dropped.values())),
                "These oscar.properties settings have no CARLOS equivalent "
                "and will be itemized (not carried) by the props phase.",
                data=dropped))
    else:
        # a BLOCKER: one of the checks this skips (ldap.enabled) is a
        # no-accept refusal at import time, so an assessment without the
        # file can return "go" for a clinic whose every staff login
        # breaks at cutover. No accept class — supply the file.
        findings.append(finding(
            "no-properties", BLOCKER,
            "oscar.properties not provided",
            "Property-based checks are skipped without it, and one of "
            "them (LDAP authentication) is a refusal the import cannot "
            "acknowledge. Rerun with --properties. No --accept flag "
            "exists for this."))


def _hex_escape_regexp_supported(query):
    """Whether this server's regex engine understands `\\x{NN}` escapes.

    MySQL < 8 and MariaDB < 10.0.5 -- the assessment hosts this file
    targets -- use the Spencer engine, which reads the escape as a
    LITERAL bracket expression. Running the B8 marker scan there would
    not fail; it would answer confidently about the wrong characters. So
    the probe is two-sided: a latin1 'Ã©' must match and plain ASCII
    must not. Anything else (including a server that errors on the
    reversed range Spencer sees) means the scan cannot be trusted here."""
    try:
        rows = query(MOJIBAKE_MARKER_PROBE)
    except Exception:                                      # noqa: BLE001
        return False
    if not rows or len(rows[0]) < 2:
        return False
    return (str(rows[0][0]).strip() == "1"
            and str(rows[0][1]).strip() == "0")


def check_text_encoding(c):
    """The charset scan, all three of the ETL's predicates.

    o19etl.detect_repairs runs THREE counts over each scanned column and
    only the first was measured here:

    * `n`     -- round-trips through latin1: repairable, and the ETL
                 refuses it unacknowledged (--accept charset-repair);
    * `multi` -- still looks double-encoded after ONE repair hop, i.e.
                 encoded more than twice. It SATISFIES the repairable
                 predicate, so the assessment used to report it as
                 ordinary mojibake and hand the operator the very flag
                 that cannot clear it;
    * `bad`   -- carries the mojibake byte signature but does NOT
                 round-trip (mixed-encoding text: mojibake bytes beside
                 raw latin1 bytes, the ordinary state of a database that
                 has been through a charset move).

    The last two are B8 and require --accept keep-unrepairable-text.
    `multi` is pure
    CONVERT/LENGTH and runs anywhere; `bad` needs a regex engine the
    2014-era assessment host may not have, so when the probe says it
    cannot be trusted the report SAYS the stop was not measured rather
    than letting a silent `go` stand in for it."""
    count_live = c.count_live
    query = c.query
    findings = c.findings
    tables = c.tables
    # --- charset / mojibake sampling --------------------------------------
    mojibake = {}
    unrepairable = {}
    marker_scan = _hex_escape_regexp_supported(query)
    guarded_scan = marker_scan and guarded_charset_supported(query)
    for t, cols in CHARSET_SCAN.items():
        if t not in tables:
            continue
        for col in cols:
            label = "{0}.{1}".format(t, col)
            quoted = "`{0}`".format(col)
            exact = (t, col) == EXACT_CHARSET_SCOPE
            known = 0
            if exact:
                try:
                    qualified = _ident(tables[t])
                    if guarded_scan:
                        stats = exact_charset_counts(query, qualified,
                                                     quoted)
                        if stats["rows"]:
                            mojibake[label] = stats["rows"]
                        if stats["bad"]:
                            unrepairable[label] = [
                                "{0} row(s) retain unresolved encoding "
                                "markers after one "
                                "approved repair path".format(stats["bad"])]
                        if any(stats["rules"].values()):
                            findings.append(finding(
                                "charset-exact-rules", INFO,
                                "exact drugs.special repair rules detected",
                                "Applied only with --accept charset-repair.",
                                data={"version": EXACT_CHARSET_VERSION,
                                      "columns": {label: stats}}))
                        continue
                    known = checked_charset_count(
                        query, qualified, exact_charset_match(quoted))
                    residual = checked_charset_count(
                        query, qualified,
                        exact_charset_residual(exact_charset_expr(quoted)))
                    if residual:
                        unrepairable[label] = [
                            "{0} row(s) carry unresolved ISO-style C1 "
                            "fragments".format(residual)]
                    if known:
                        per_rule = dict((rule[0], checked_charset_count(
                            query, qualified,
                            exact_charset_match(quoted, (rule,))))
                                        for rule in EXACT_CHARSET_RULES)
                        findings.append(finding(
                            "charset-exact-rules", INFO,
                            "exact drugs.special repair rules detected",
                            "Candidate verification completes on the target.",
                            data={"version": EXACT_CHARSET_VERSION,
                                  "rows": known, "rules": per_rule}))
                except Exception as exc:
                    if _absent_object(str(exc)):
                        c.absent_objects[label] = str(exc)
                    else:
                        c.query_errors[label] = str(exc)
                    continue
            n = count_live(t, double_encoded_predicate(col))
            # These lanes are disjoint: the exact C1 sequences cannot
            # round-trip through the Windows-1252 predicate.
            n += known
            multi = count_live(t, "({0}) AND ({1})".format(
                double_encoded_predicate(col),
                double_encoded_expr(REPAIR_TEMPLATE.format(quoted))))
            if multi > 0:
                # both halves can hit the same column; neither may
                # overwrite the other's count in the report
                unrepairable.setdefault(label, []).append(
                    "{0} row(s) still double-encoded after one repair — "
                    "encoded more than twice".format(multi))
            partial = (count_live(t, partial_charset_repair(quoted))
                       if marker_scan and not exact and n > multi else 0)
            if partial:
                unrepairable.setdefault(label, []).append(
                    "{0} row(s) retain mixed encoding after one repair"
                    .format(partial))
            if n > multi + partial:
                mojibake[label] = n - multi - partial
            if not marker_scan:
                continue
            if exact:
                # Known tokens are checked on their exact-only output,
                # without a speculative latin1 conversion of valid ≤/–.
                try:
                    known_bad = checked_charset_count(
                        query, qualified,
                        "{0} AND {1}".format(
                            exact_charset_match(quoted),
                            charset_marker(exact_charset_expr(quoted))))
                except Exception as exc:
                    c.query_errors[label] = str(exc)
                    continue
                if known_bad:
                    unrepairable.setdefault(label, []).append(
                        "{0} row(s) retain mojibake after exact "
                        "replacement".format(known_bad))
            source = quoted
            bad = count_live(t, "{0} IS NOT NULL AND {0} REGEXP {1} AND "
                                "NOT ({2}){3}".format(
                                    source, TEXT_ENCODING_MARKER_RE,
                                    double_encoded_expr(source),
                                    " AND NOT {0}".format(
                                        exact_charset_match(quoted))
                                    if exact else ""))
            if bad > 0:
                unrepairable.setdefault(label, []).append(
                    "{0} row(s) carry mojibake bytes that do not "
                    "round-trip".format(bad))
    if not guarded_scan and EXACT_CHARSET_SCOPE[0] in tables:
        findings.append(finding(
            "charset-exact-unmeasured", ADVISORY,
            "full drugs.special candidate validation runs on the target",
            "Exact-pattern and ISO-style C1 counts were measured here. "
            "The target verifies repair candidates before copying. It "
            "requires sign-off for values that need to be kept as-is."))
    if unrepairable:
        findings.append(finding(
            "B8-charset-unrepairable", BLOCKER,
            "text in {0} column(s) that the latin1->utf8mb4 repair "
            "cannot fix".format(len(unrepairable)),
            "With --accept keep-unrepairable-text, the import keeps "
            "these values as stored in OSCAR 19 for clinical review.",
            accept=KEEP_UNREPAIRABLE_TEXT,
            data=dict((k, "; ".join(v)) for k, v in unrepairable.items())))
    if mojibake:
        # a BLOCKER, not an advisory: the ETL refuses outright without
        # --accept charset-repair, and it refuses at P4 — after the
        # pre-import snapshot and the full staging restore. An assessment
        # that says "go" here costs the clinic a cutover window.
        findings.append(finding(
            "charset-mojibake", BLOCKER,
            "double-encoded text detected in {0} column(s)"
            .format(len(mojibake)),
            "The import applies the lossless repair per value with "
            "--accept charset-repair.", accept="charset-repair",
            data=mojibake))
    if not marker_scan:
        findings.append(finding(
            "charset-b8-unmeasured", ADVISORY,
            "some unrepairable text could not be measured on "
            "this server",
            "This server's regex engine does not understand the "
            "\\x{NN} escapes the mojibake byte signature needs (MySQL < "
            "8 / MariaDB < 10.0.5), so mixed-encoding text — mojibake "
            "bytes beside raw latin1 bytes — will be counted on the "
            "target. Values encoded more than twice were checked here."))


#: integer types by range, for adaptive_type_refusal. MySQL's display
#: width (`int(11)`) is not part of the range and is ignored.
ADAPTIVE_INT_RANK = {"tinyint": 1, "smallint": 2, "mediumint": 3,
                     "int": 4, "integer": 4, "bigint": 5}
#: character types, measured by what they declare
ADAPTIVE_TEXT_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext",
                       "longtext")
#: byte-string types, the same way
ADAPTIVE_BINARY_TYPES = ("binary", "varbinary", "tinyblob", "blob",
                         "mediumblob", "longblob")
#: the byte capacity of the string types declared without a length
ADAPTIVE_LOB_BYTES = {"tinytext": 255, "text": 65535,
                      "mediumtext": 16777215, "longtext": 4294967295,
                      "tinyblob": 255, "blob": 65535,
                      "mediumblob": 16777215, "longblob": 4294967295}
#: the most bytes one character takes in utf8mb4, CARLOS's character set
ADAPTIVE_MAX_CHAR_BYTES = 4
#: source character sets whose bytes ARE utf8mb4's, with the most bytes
#: one of their characters takes; any other is counted at
#: ADAPTIVE_MAX_CHAR_BYTES for each byte it stores
ADAPTIVE_UTF8_CHARSETS = {"utf8mb4": 4, "utf8mb3": 3, "utf8": 3}
#: the types whose zero date the copy stores as NULL in a nullable CARLOS
#: column (o19etl.sanitize_expr)
ADAPTIVE_ZERO_DATE_TYPES = ("date", "datetime", "timestamp")


def printable(text):
    """`text` with every control or format character written as an escape
    (`\\n`, `\\x1b`, `\\u2028`) and everything else as it is, so a name or
    declaration read from the source can neither start a report line of
    its own nor reach a terminal as a control sequence. A deliberate copy
    of o19etl.printable, held to the same answers by
    tests/test_sql_escape_contract.py."""
    out = []
    for ch in str(text):
        if ch.isprintable():
            out.append(ch)
        elif ch in "\n\r\t":
            out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch])
        elif ord(ch) < 0x100:
            out.append("\\x{0:02x}".format(ord(ch)))
        elif ord(ch) < 0x10000:
            out.append("\\u{0:04x}".format(ord(ch)))
        else:
            out.append("\\U{0:08x}".format(ord(ch)))
    return "".join(out)


def _value_members(text):
    """The members of an ENUM or SET declaration's `('a','b')`, each
    exactly as stored -- case, inner spaces and all -- whether written the
    way information_schema's COLUMN_TYPE quotes it (`''` for a quote,
    `\\\\` for a backslash) or in DDL (`enum('a', "b")`). None when the
    list is not one this can read.

    The members are values: two declarations hold the same ones only when
    every member matches character for character, so nothing here may
    fold case or squeeze a space (`'Not Set'` is not `'NotSet'`)."""
    text = text.strip()
    if len(text) < 2 or text[0] != "(" or text[-1] != ")":
        return None
    members, i, end = [], 1, len(text) - 1
    while True:
        while i < end and text[i].isspace():
            i += 1
        if i >= end or text[i] not in "'\"":
            return None
        quote, i, member = text[i], i + 1, []
        while True:
            if i >= end:
                return None
            ch = text[i]
            if ch == "\\":
                # COLUMN_TYPE writes a backslash as `\\`; DDL may escape a
                # quote. Any other escape is not read: no guessing at data.
                if i + 1 >= end or text[i + 1] not in "\\'\"":
                    return None
                member.append(text[i + 1])
                i += 2
            elif ch == quote:
                if i + 1 < end and text[i + 1] == quote:
                    member.append(quote)
                    i += 2
                else:
                    i += 1
                    break
            else:
                member.append(ch)
                i += 1
        members.append("".join(member))
        while i < end and text[i].isspace():
            i += 1
        if i == end:
            break
        if text[i] != ",":
            return None
        i += 1
    return members


def _value_list(text):
    """The `('a','b')` of an ENUM or SET declaration in one spelling: its
    members (_value_members) quoted the way information_schema's
    COLUMN_TYPE quotes them, with nothing between them. None when the
    list is not one this can read."""
    members = _value_members(text)
    if members is None:
        return None
    return "(" + ",".join("'" + m.replace("\\", "\\\\").replace("'", "''") + "'"
                          for m in members) + ")"


def _type_parts(column_type):
    """(base, the rest, unsigned) of an information_schema COLUMN_TYPE,
    lower-cased: `int(10) unsigned` -> ('int', '(10)', True). ZEROFILL
    is unsigned, as the server spells it (`int(11) unsigned zerofill`).

    An ENUM or SET keeps its value list as data (_value_list): a list
    that cannot be read stays exactly as written, so it matches only the
    same text."""
    raw = str(column_type or "").strip()
    first = raw.split("(", 1)[0].split()
    head = first[0].lower() if first else ""
    if head in ("enum", "set"):
        listed = _value_list(raw[len(head):])
        return head, raw[len(head):] if listed is None else listed, False
    text = " ".join(raw.split()).lower()
    rest = text[len(head):]
    words = rest.split()
    unsigned = "unsigned" in words or "zerofill" in words
    rest = rest.replace("zerofill", "").replace("unsigned", "")
    return head, "".join(rest.split()), unsigned


def _shown_type(column_type):
    """A declaration as the refusal reasons, the run report and the
    ledger's text show it: on one line with its words single-spaced, a
    control character written as its escape (printable). An ENUM or SET
    is shown by its kind and how many members it lists, never by them:
    its members can be values (o19debug.declared_type keeps them out of
    the trace for the same reason), and this text reaches the console,
    report.txt and the preflight's printed report. The declarations
    themselves are recorded in adaptation-ledger.json, which is
    root-only."""
    base, _rest, _unsigned = _type_parts(column_type)
    if base in ("enum", "set"):
        members = _value_members(str(column_type or "").strip()[len(base):])
        if members is None:
            return base + " (a member list this cannot read)"
        return "{0} ({1} member{2})".format(
            base, len(members), "" if len(members) == 1 else "s")
    return printable(" ".join(str(column_type).split()))


def _declared_length(rest):
    """N of a `(N)` declaration, or None."""
    if len(rest) > 2 and rest[0] == "(" and rest[-1] == ")" \
            and rest[1:-1].isdigit():
        return int(rest[1:-1])
    return None


def _a(type_text):
    """A declared type with its article, as the refusal reasons say it."""
    return ("an " if type_text[:1].lower() in "aeiou" else "a ") + type_text


def _text_capacity(base, length, charset):
    """(most characters, most bytes once in utf8mb4) a value of a text
    declaration can carry; either is None when the declaration does not
    say. A TEXT stores bytes, so it can hold as many characters as bytes."""
    per_char = ADAPTIVE_UTF8_CHARSETS.get(str(charset or "").lower())
    if base in ("char", "varchar"):
        if length is None:
            return None, None
        return length, length * (per_char or ADAPTIVE_MAX_CHAR_BYTES)
    size = ADAPTIVE_LOB_BYTES[base]
    return size, size * (1 if per_char else ADAPTIVE_MAX_CHAR_BYTES)


def adaptive_type_refusal(source_type, carlos_type, source_charset=None):
    """Why a source column declared `source_type` (its text stored in
    `source_charset`) cannot fill a CARLOS column declared `carlos_type`
    with every value arriving unchanged; None when it can: the same
    declaration; an integer into one that holds its range; text or bytes
    into a declaration that holds every value the source's can, in
    utf8mb4 for text (CHAR and BINARY only from their own kind).

    A deliberate copy of o19etl.adaptive_type_refusal, which this file
    may not import and which says why at length;
    tests/test_sql_escape_contract.py holds the two to the same answers."""
    s_base, s_rest, s_unsigned = _type_parts(source_type)
    t_base, t_rest, t_unsigned = _type_parts(carlos_type)
    if not s_base:
        return "the dump does not report its type"
    if not t_base:
        return "the manifest records no type for CARLOS's column"
    source = _shown_type(source_type)
    carlos = _shown_type(carlos_type)
    wider = "{0} can hold values CARLOS's {1} cannot".format(_a(source), carlos)
    if s_base in ADAPTIVE_INT_RANK and t_base in ADAPTIVE_INT_RANK:
        s_rank, t_rank = ADAPTIVE_INT_RANK[s_base], ADAPTIVE_INT_RANK[t_base]
        if s_unsigned and not t_unsigned:
            # an unsigned value needs the next type up to stay positive
            fits = t_rank > s_rank
        else:
            # a negative value has nowhere to go in an unsigned column
            fits = t_rank >= s_rank and not (t_unsigned and not s_unsigned)
        return None if fits else wider
    s_len, t_len = _declared_length(s_rest), _declared_length(t_rest)
    if s_base in ADAPTIVE_TEXT_TYPES and t_base in ADAPTIVE_TEXT_TYPES:
        if t_base == "char" and s_base != "char":
            return ("CARLOS's {0} drops the trailing spaces {1} keeps"
                    .format(carlos, _a(source)))
        chars, octets = _text_capacity(s_base, s_len, source_charset)
        if t_base in ("char", "varchar"):
            fits = None not in (chars, t_len) and chars <= t_len
        else:
            fits = octets is not None and octets <= ADAPTIVE_LOB_BYTES[t_base]
            if not fits and s_base not in ("char", "varchar"):
                # what decided it is the character set, so say which
                return ("{0} in {1} can hold values CARLOS's {2} cannot "
                        "once in utf8mb4".format(
                            _a(source), source_charset or "an unreported "
                            "character set", carlos))
        return None if fits else wider
    if s_base in ADAPTIVE_BINARY_TYPES and t_base in ADAPTIVE_BINARY_TYPES:
        if t_base == "binary":
            if (s_base, s_len) == ("binary", t_len):
                return None
            if s_base == "binary" and None not in (s_len, t_len) \
                    and s_len > t_len:
                return wider
            return ("CARLOS's {0} would pad {1} value to its own length"
                    .format(carlos, _a(source)))
        size = (s_len if s_base in ("binary", "varbinary")
                else ADAPTIVE_LOB_BYTES[s_base])
        limit = t_len if t_base == "varbinary" else ADAPTIVE_LOB_BYTES[t_base]
        fits = None not in (size, limit) and size <= limit
        return None if fits else wider
    if (s_base, s_rest, s_unsigned) == (t_base, t_rest, t_unsigned):
        return None
    if s_base in ("enum", "set") and s_base == t_base:
        # shown by kind and count, never by member (_shown_type), so this
        # says what the rule asks of the members, not which one differs
        return ("{0} is copied only into one that lists the same members "
                "in the same order, each spelled the same, and CARLOS's "
                "{1} does not".format(_a(source), carlos))
    return "{0} value would be converted to fit CARLOS's {1}".format(
        _a(source), carlos)


def adaptive_type_ok(source_type, carlos_type, source_charset=None):
    """Whether a source column can fill a CARLOS column with every value
    arriving unchanged: adaptive_type_refusal has no reason against it."""
    return adaptive_type_refusal(source_type, carlos_type,
                                 source_charset) is None


def adaptive_value_refusal(source_type, carlos_type, source_nullable, rule):
    """Why the copy itself would change a value the source column can
    hold, once its type fits; None when it changes none: a NULL into a
    column CARLOS cannot keep one in (NOT NULL, or a Java primitive), or a
    zero date into a nullable DATE, DATETIME or TIMESTAMP, which the copy
    stores as NULL. `rule` is the manifest's ruling on CARLOS's column
    (`nullable`, `primitive`); what it does not say is read the way that
    refuses, and so is a source nullability the server does not report.

    A deliberate copy of o19etl.adaptive_value_refusal, which says why at
    length; tests/test_sql_escape_contract.py holds the two to the same
    answers."""
    rule = rule if isinstance(rule, dict) else {}
    carlos_nullable = rule.get("nullable")
    primitive = rule.get("primitive") is True
    source = _shown_type(source_type)
    carlos = _shown_type(carlos_type)
    if source_nullable is not False and (carlos_nullable is not True
                                         or primitive):
        held = ("a nullable {0} can hold NULL".format(source)
                if source_nullable else
                "the dump does not say whether its {0} can hold NULL"
                .format(source))
        if primitive:
            why = ("CARLOS reads its {0} as a Java primitive, which cannot"
                   .format(carlos))
        elif carlos_nullable is False:
            why = "CARLOS's {0} NOT NULL cannot".format(carlos)
        else:
            why = ("the manifest does not say whether CARLOS's {0} can"
                   .format(carlos))
        return "{0}, and {1}".format(held, why)
    if (_type_parts(carlos_type)[0] in ADAPTIVE_ZERO_DATE_TYPES
            and carlos_nullable is not False):
        if carlos_nullable:
            return ("{0} can hold a zero date, which the copy stores as "
                    "NULL in CARLOS's nullable {1}".format(_a(source),
                                                          carlos))
        return ("{0} can hold a zero date, which the copy stores as NULL "
                "if CARLOS's {1} is nullable, and the manifest does not say"
                .format(_a(source), carlos))
    return None


def adaptive_decisions(entry, src_cols):
    """The adaptive rule's decision on every `adaptive` column of one
    manifest entry that the source carries (column, source_column,
    source_type, source_charset, source_nullable, carlos_type,
    carlos_nullable, carlos_primitive, origin, refusal), matched
    case-insensitively. `src_cols` is the names alone (no type is known,
    so every one is refused), {name: COLUMN_TYPE}, or {name: {column_type,
    charset, nullable}} as live_column_inventory reads them.

    A deliberate copy of o19etl.adaptive_decisions: this one decides what
    the operator signs off on, that one what the copy writes. Pinned in
    tests/test_sql_escape_contract.py."""
    rules = entry.get("adaptive") or {}
    if not rules:
        return []
    # a column the map already reads -- copied, renamed from or dropped --
    # is never ALSO an adaptive one, whatever the manifest says
    mapped = set(c.lower() for c in entry.get("cols", []))
    mapped.update(entry.get("renames", {}).get(c, c).lower()
                  for c in entry.get("cols", []))
    mapped.update(c.lower() for c in entry.get("dropped", {}))
    plain_copy = entry.get("class", "copy") == "copy"
    lower = dict((c.lower(), c) for c in src_cols)
    out = []
    for col, rule in sorted(rules.items()):
        real = lower.get(col.lower())
        if real is None or col.lower() in mapped:
            continue
        info = src_cols[real] if isinstance(src_cols, dict) else None
        if isinstance(info, dict):
            source_type = info.get("column_type") or ""
            charset = info.get("charset") or None
            nullable = info.get("nullable")
        else:
            source_type, charset, nullable = info or "", None, None
        if nullable not in (True, False):
            nullable = None
        rule = rule if isinstance(rule, dict) else {}
        carlos_type = rule.get("type") or ""
        carlos_nullable = rule.get("nullable")
        if not plain_copy:
            refusal = "the table is not plainly copied"
        else:
            refusal = adaptive_type_refusal(source_type, carlos_type,
                                            charset)
            if refusal is None:
                refusal = adaptive_value_refusal(source_type, carlos_type,
                                                 nullable, rule)
        out.append({
            "column": col, "source_column": real,
            "source_type": source_type, "source_charset": charset,
            "source_nullable": nullable, "carlos_type": carlos_type,
            "carlos_nullable": (carlos_nullable
                                if carlos_nullable in (True, False)
                                else None),
            "carlos_primitive": rule.get("primitive") is True,
            "origin": rule.get("origin") or "", "refusal": refusal})
    return out


def adaptive_columns(entry, src_cols):
    """(source spelling, CARLOS column) for every `adaptive` column the
    copy fills from this source (adaptive_decisions, without a refusal).
    A deliberate copy of o19etl.adaptive_columns."""
    return [(d["source_column"], d["column"])
            for d in adaptive_decisions(entry, src_cols)
            if d["refusal"] is None]


def unknown_columns(entry, col_names):
    """Staged columns the manifest neither copies, renames nor lists as
    dropped (vendor-fork additions) -- matched case-insensitively.

    A deliberate copy of o19etl.unknown_columns, which this file may not
    import, and the two must agree EXACTLY: this copy decides whether the
    operator is shown the B2-unknown-columns blocker and what
    `--accept unknown-as-archive` is signing off on ("each is preserved
    on the live table as import_archived_<column> ... never silently
    dropped"), while the ETL copy, through archived_column_plan, decides
    what is actually preserved. A divergence is invisible downstream:
    o19etl.archived_column_parity iterates the `import_archived_` columns
    the ETL side PRODUCED, so a column the preflight called unknown and
    the ETL called known has no target column to iterate and P7 reports a
    clean import over an orphaned column. Pinned in
    tests/test_sql_escape_contract.py.

    `col_names` is the names alone, or the columns with their
    declarations (adaptive_decisions): with them, an `adaptive` column
    the copy fills (adaptive_columns) is known, as it is to the ETL;
    without them none is."""
    known = set(entry.get("renames", {}).get(c, c).lower()
                for c in entry.get("cols", []))
    known.update(c.lower() for c in entry.get("dropped", {}))
    known.update(s.lower() for s, _c in adaptive_columns(entry, col_names))
    return sorted(c for c in col_names if c.lower() not in known)


def check_unknown_columns(c, schema_map):
    """Columns the manifest has no home for (import mode only).

    Needs the schema manifest, so the standalone assessment says so
    rather than reporting a clean column inventory it never took."""
    findings = c.findings
    # --- column-level unknowns (import mode only) -------------------------
    if schema_map is not None:
        unknown_cols = {}
        for t, entry in schema_map.TABLES.items():
            if entry.get("class") not in ("copy", "merge"):
                continue
            columns = c.columns.get(c.tables.get(t), ())
            extra = unknown_columns(entry, columns)
            if entry["class"] == "copy":
                history = chart_history_columns(t, columns)
                extra = [col for col in extra if col not in history]
            if extra:
                unknown_cols[t] = extra
        if unknown_cols:
            findings.append(finding(
                "B2-unknown-columns", BLOCKER,
                "{0} table(s) carry columns the manifest does not know"
                .format(len(unknown_cols)),
                "Vendor-fork columns. If accepted, each is preserved on "
                "the live table as import_archived_<column> (source type, "
                "every row) and captured to an o19_archive shadow table "
                "as well -- never silently dropped.",
                accept="unknown-as-archive", data=unknown_cols))
        check_adaptive_columns(c, schema_map)
    else:
        # An ADVISORY, not an INFO, and worded as a gap rather than as a
        # schedule. "column-level unknown detection runs in import mode"
        # reads as "the vendor-column inventory happens later"; what it
        # actually means is that a whole class of P4 refusals NO --accept
        # can clear is unmeasured here, so a `go` is silence about them
        # rather than a clearance.
        findings.append(finding(
            "column-checks-deferred", ADVISORY,
            "column-level checks could not run without a CARLOS schema "
            "to compare against",
            "The vendor-column inventory needs the installed CARLOS manifest. "
            "Run import-o19 --dry-run on the CARLOS host to check those columns "
            "and detect overlength values using the target's actual widths and "
            "encodings. Numeric-coercion checks run before the copy. A value "
            "that would be truncated has no --accept override."))


def adaptation_columns(entry, live):
    """(copied, ruling) for one manifest entry over one table's live
    columns (as adaptive_decisions takes them):

    * copied: the CARLOS columns the copy fills from the source's
      same-named column (adaptive_decisions, without a refusal);
    * ruling: {source column: reason} for each source column that shares
      a name with a CARLOS column the map leaves unfilled and is NOT
      copied into it -- the manifest holds it (`held`), or the adaptive
      rule refuses it (adaptive_type_refusal says why). Each stays an
      unknown column, archived as before; the reason is what a manifest
      ruling would have to answer.

    Names and declared types only: nothing here reads a row."""
    lower = dict((n.lower(), n) for n in live)
    decisions = adaptive_decisions(entry, live)
    ruling = {}
    for col, reason in sorted(entry.get("held", {}).items()):
        real = lower.get(col.lower())
        if real is not None:
            ruling[real] = reason
    for d in decisions:
        if d["refusal"] is not None:
            ruling[d["source_column"]] = d["refusal"]
    return [d["column"] for d in decisions if d["refusal"] is None], ruling


def check_adaptive_columns(c, schema_map):
    """Report the columns the adaptive rule copies and those it rules out
    (import mode only: it reads the schema manifest's `adaptive` and
    `held` lists, generated by generate_manifests.py).

    Neither finding changes the verdict. A ruled-out column is already
    counted by B2-unknown-columns and preserved by its sign-off; this
    says why CARLOS's same-named column was not used for it."""
    adapted, ruling = {}, {}
    for t, entry in sorted(schema_map.TABLES.items()):
        if entry.get("class") not in ("copy", "merge"):
            continue
        live = c.columns.get(c.tables.get(t), ())
        copied, ruled = adaptation_columns(entry, live)
        if copied:
            adapted[t] = copied
        for col, reason in ruled.items():
            ruling["{0}.{1}".format(t, col)] = reason
    if adapted:
        c.findings.append(finding(
            "adaptive-columns", INFO,
            "{0} column(s) in {1} table(s) the OSCAR 19 map does not carry "
            "will fill CARLOS's same-named columns".format(
                sum(len(v) for v in adapted.values()), len(adapted)),
            "CARLOS has each under the same name and the source's type "
            "holds every value unchanged, so the import copies it there "
            "instead of archiving it. The adaptation ledger names the "
            "dated OSCAR script each one came with.",
            data=adapted))
    if ruling:
        c.findings.append(finding(
            "columns-need-ruling", ADVISORY,
            "{0} source column(s) share a name with a CARLOS column the "
            "import does not fill from them".format(len(ruling)),
            "Each keeps the treatment of a column the manifest does not "
            "know (B2-unknown-columns): preserved as "
            "import_archived_<column>, never dropped. The reason given is "
            "why it was not copied; mapping one into CARLOS's column needs "
            "a manifest ruling.",
            data=ruling))


#: how many script names one fingerprint list shows before it says how
#: many more there are: the lists name exceptions, and a long one is a
#: sign the source is not on either line rather than something to read
FINGERPRINT_LIST_LIMIT = 12


def patch_states(present, province):
    """(script, origin, state) for each dated schema script of this
    province (SCHEMA_PATCHES), in date order. `present` is the source's
    tables and `table.column`s, lower-cased. The state is 'present' when
    every object the script left is there, 'absent' when none is, and
    'partial' between."""
    out = []
    for name, origin, prov, markers in SCHEMA_PATCHES:
        if prov and prov != province:
            continue
        hits = sum(1 for m in markers if m in present)
        if hits == len(markers):
            state = "present"
        elif hits == 0:
            state = "absent"
        else:
            state = "partial"
        out.append((name, origin, state))
    return out


def patch_level(states):
    """The index splitting `states` best into present-before and
    absent-after: the number of scripts at the start of the list that a
    source at one patch level has. Partial scripts do not vote; a tie
    goes to the later split."""
    score = sum(1 for _n, _o, s in states if s == "absent")
    best, best_at = score, 0
    for i, (_n, _o, state) in enumerate(states):
        if state == "present":
            score += 1
        elif state == "absent":
            score -= 1
        if score >= best:
            best, best_at = score, i + 1
    return best_at


def _capped(names):
    """A fingerprint list, cut at FINGERPRINT_LIST_LIMIT with a count."""
    names = list(names)
    if len(names) <= FINGERPRINT_LIST_LIMIT:
        return names
    return names[:FINGERPRINT_LIST_LIMIT] + [
        "... {0} more".format(len(names) - FINGERPRINT_LIST_LIMIT)]


def source_fingerprint(live_names, columns, province):
    """Which line and patch level the source's schema looks like, from
    its table and column names alone: never a row.

    OSCAR's dated scripts (`update-YYYY-MM-DD.sql`) each leave tables or
    columns behind; SCHEMA_PATCHES lists them (generated, see the block's
    comment). The OSCAR 19 commit's own scripts set the patch level; the
    scripts only later lines carry (upstream `stable`, Open-O) are
    counted apart, because finding them says the source left the OSCAR
    line at some point. Returns the finding's data, or None when the
    source shows no columns to read."""
    if not columns:
        return None
    present = set(t.lower() for t in live_names)
    for table, cols in columns.items():
        for col in cols:
            present.add("{0}.{1}".format(table.lower(), col.lower()))
    states = patch_states(present, province)
    oscar = [s for s in states if s[1] == "oscar"]
    later = [s for s in states if s[1] != "oscar"]
    cut = patch_level(oscar)

    def tally(rows):
        out = {"present": 0, "absent": 0, "partial": 0}
        for _n, _o, state in rows:
            out[state] += 1
        return out

    return {
        "oscar_scripts": tally(oscar),
        "patch_level": oscar[cut - 1][0] if cut else "none",
        # the cut is where present gives way to absent; when no script
        # up to it is wholly there, it is an estimate, and says so
        "patch_level_estimated": bool(cut) and not any(
            s == "present" for _n, _o, s in oscar[:cut]),
        "absent_before_level": _capped(
            n for n, _o, s in oscar[:cut] if s == "absent"),
        "present_after_level": _capped(
            n for n, _o, s in oscar[cut:] if s == "present"),
        "partial": _capped(n for n, _o, s in states if s == "partial"),
        "later_line_scripts": tally(later),
        "later_line_present": _capped(
            n for n, _o, s in later if s == "present"),
        "scripts_without_markers": SCHEMA_PATCH_UNMARKED,
    }


def check_source_fingerprint(c, province):
    """Report the source's line and patch level (source_fingerprint).

    Informational only: no verdict and no import decision reads it. It
    tells the operator what is being migrated -- an OSCAR 19 at its own
    patch level, an older OSCAR, or one that took later-line scripts --
    which is what to say when asking for a manifest ruling."""
    data = source_fingerprint(c.live_names, c.columns, province)
    if data is None:
        return
    level = data["patch_level"]
    later = data["later_line_scripts"]["present"]
    if level == "none":
        title = "source schema shows none of OSCAR's dated scripts"
    elif data["patch_level_estimated"]:
        title = ("source schema's patch level is estimated at {0}: no "
                 "dated script up to it is wholly present".format(level))
    else:
        title = ("source schema matches OSCAR's dated scripts through "
                 "{0}".format(level))
    if later:
        title += ("; {0} script(s) only later lines (stable, Open-O) "
                  "carry are present too".format(later))
    c.findings.append(finding(
        "source-fingerprint", INFO, title,
        "Read from table and column names, never from a row. A dated "
        "script counts as present when every table or column it left is "
        "there. The patch level is where the OSCAR 19 commit's scripts "
        "stop being present, an estimate when none up to it is wholly "
        "present; the lists name the exceptions. Nothing the import "
        "decides reads this.",
        data=data))


def record_inventory(c):
    """Row counts for the sanity-anchor tables, plus database size."""
    query = c.query
    count_live = c.count_live
    findings = c.findings
    tables = c.tables
    schema_expr = c.schema_expr
    # --- inventory (sanity anchors) ---------------------------------------
    inv = {}
    for t in INVENTORY_TABLES:
        if t in tables:
            inv[t] = count_live(t)
    # The size figure is an operator convenience, not an input to any
    # verdict, so it must never abort the assessment: a locked-down account
    # can be refused information_schema (RuntimeError from the client), and a
    # schema whose tables hold no data pages answers NULL, which the batch
    # reader hands back as text (ValueError). Record WHY it is missing rather
    # than swallowing the error -- an inventory that silently omits the line
    # reads as "this database has no size", and the operator has no way to
    # tell a refused query from a genuinely empty one. The client's stderr
    # carries no credentials by construction (see make_cli_query).
    try:
        size_rows = query(
            "SELECT ROUND(SUM(DATA_LENGTH + INDEX_LENGTH)/1048576) FROM "
            "information_schema.TABLES WHERE TABLE_SCHEMA = {0}"
            .format(schema_expr))
        inv["_database_mb"] = int(float(size_rows[0][0]))
    except (RuntimeError, IndexError, ValueError, TypeError) as exc:
        inv["_database_mb_unavailable"] = str(exc)
    inv["_tables"] = len(tables)
    findings.append(finding("inventory", INFO, "database inventory",
                            data=inv))


def report_query_diagnostics(c):
    """Patch-level variance (INFO) and failed checks (BLOCKER).

    A check that could not RUN is never treated as "zero rows": an
    unreadable table is a hard no-go with no --accept flag, while a
    table or column this patch level simply does not carry is reported
    and nothing more."""
    findings = c.findings
    query_errors = c.query_errors
    absent_objects = c.absent_objects
    # --- patch-level variance: reported, never a verdict -----------------
    if absent_objects:
        findings.append(finding(
            "absent-objects", INFO,
            "{0} check(s) named a table or column this dump does not "
            "carry".format(len(absent_objects)),
            "A lower patch level than the manifest's superset. The "
            "importer skips what is absent and reports it; the target's "
            "default stands for a missing column.", data=absent_objects))

    # --- query errors: a check that could not run is a hard no-go --------
    if query_errors:
        findings.append(finding(
            "query-errors", BLOCKER,
            "{0} check(s) could not be completed".format(len(query_errors)),
            "A count failed (privilege, corrupt table, ...). An unreadable "
            "table is never treated as empty: fix the access and rerun. "
            "No --accept flag exists for this.", data=query_errors))


def preflight_verdict(findings, accepted):
    """Reduce the findings to a verdict.

    Returns ``(verdict, exit_code, acknowledged, outstanding)``. A blocker
    with no --accept flag can never be signed off; one whose flag the
    operator passed is acknowledged; one whose flag they did not pass is
    what stands between them and a `go`.
    """
    outstanding = []
    acknowledged = []
    hard = []
    for f in findings:
        if f["severity"] != BLOCKER:
            continue
        flag = f.get("accept")
        if flag and flag in accepted:
            acknowledged.append(f["id"])
        elif flag:
            outstanding.append(f)
        else:
            hard.append(f)
    if hard:
        return "no-go", 2, acknowledged, outstanding
    if outstanding:
        return "go-with-acknowledgements", 1, acknowledged, outstanding
    return "go", 0, acknowledged, outstanding


def run_checks(query, properties=None, province="on", accepted=(),
               schema_map=None, db_name=None):
    """Run every preflight check; return the report dict.

    query        callable(sql) -> list of rows (lists of strings)
    properties   parsed clinic properties dict, or None if not provided
    accepted     iterable of --accept class names already granted
    schema_map   the o19map_schema module (import mode only) — enables
                 column-level unknown detection
    db_name      schema to introspect via information_schema (defaults to
                 DATABASE() of the connection)
    """
    accepted = set(accepted)
    findings = []
    query_errors = {}
    # tables/columns this patch level does not carry: reported, never a
    # blocker (see _absent_object)
    absent_objects = {}

    def count(table, where=None):
        """_count that FAILS CLOSED: an error is recorded (and becomes a
        no-go blocker below) and counts as 0 only for the purpose of not
        double-reporting the table.

        An error naming an absent table or column is the exception. The
        importer anticipates patch-level variance — o19etl.effective_entry
        skips a column the dump does not carry and lets the target's
        default stand — so routing it into the query-errors blocker
        produces an unacceptable `no-go` for a clinic the import
        supports, with a diagnosis (privileges, corruption) that is
        simply wrong. Where an absent column is instead a P4 REFUSAL the
        caller raises its own blocker; see check_facility_and_clinic."""
        n = _count(query, table, where)
        if isinstance(n, tuple):
            label = table if where is None else "{0} [{1}]".format(
                table, where[:60])
            if _absent_object(n[1]):
                absent_objects[label] = n[1]
            else:
                query_errors[label] = n[1]
            return 0
        return n

    # --- province gate ----------------------------------------------------
    # Each generated profile above was curated for ONE province and
    # stamps which (O19_PROFILE). A host assessed against another
    # province's rulings would get the wrong table classes, the wrong
    # patient-data list and the wrong dropped columns -- quietly, since
    # every ruling would still be a ruling.
    #
    # bind() points the per-province names at this host's profile and is
    # a no-op for a province this build does not carry, so the assertion
    # below is what refuses that host. Binding here rather than in main()
    # keeps the two together: the function that gates is the function
    # that binds, and a caller reaching run_checks by any other route
    # (the tests do) cannot get an unbound assessment.
    bind(province)
    if province != O19_PROFILE:
        findings.append(finding(
            "province", BLOCKER,
            "this check carries the '{0}' manifest and the host is "
            "province '{1}'".format(O19_PROFILE, province),
            "Every table ruling here was curated against one province's "
            "CARLOS schema. Install a carlos-ctl whose manifest profile "
            "matches the host, or correct the host's province. No "
            "--accept flag exists for this."))
    elif province not in SUPPORTED_PROVINCES:
        # carried is not supported: the rulings for this province exist
        # and are reviewable, but no end-to-end rehearsal has run against
        # them yet, so the assessment must not read as "you may migrate".
        findings.append(finding(
            "province", BLOCKER,
            "the {0!r} manifest profile has not completed an end-to-end "
            "migration rehearsal".format(province),
            "Every table ruling for this province is curated and shipped, "
            "but the import verb refuses a province until a full "
            "rehearsal has taken a clinic database of that province from "
            "P0 to a passing verification. Supported in this build: "
            "{0}. No --accept flag exists for this."
            .format(", ".join(SUPPORTED_PROVINCES))))

    (schema_expr, tables, live_names, live_to_manifest,
     known_live_lower) = live_table_inventory(query, findings, db_name)

    def count_live(manifest_name, where=None):
        return count(tables[manifest_name], where)

    c = PreflightState(query, count, count_live, findings, accepted,
                       query_errors, absent_objects, schema_expr, tables,
                       live_names, live_to_manifest, known_live_lower)
    # first: everything below reads `tables`, and `tables` is only as
    # complete as this account's privileges make it
    check_account_reach(c)
    c.columns = live_column_inventory(c)
    check_carried_credentials(c)
    check_oauth_grants(c)
    locked_notes = check_locked_notes(c)
    copied = (name for name, kind in KNOWN_TABLES.items() if kind == "copy")
    for problem in unsupported_form_history(c.live_names, c.columns, copied, c.count):
        findings.append(finding("unsupported-form-history", BLOCKER,
                                "unsupported chart form history", problem))
    for table, live in sorted(c.tables.items()):
        if KNOWN_TABLES.get(table) != "copy":
            continue
        history = chart_history_columns(table, c.columns.get(live, ()))
        if history:
            excluded = ["BINARY `{0}` = '{1}'".format(
                col, "CDC" if col.lower() == "chart_type" else "1") for col in history]
            archived = c.count(live, " OR ".join(excluded))
            if archived:
                findings.append(finding(
                    "archived-chart-forms", ADVISORY, "archived chart forms remain separate",
                    "{0}: {1} revision(s) remain outside the chart, including archived forms "
                    "and CDC plots. o19_archive keeps the complete table.".format(table, archived)))
    check_unknown_tables(c)
    check_patient_data_in_absent_tables(c)
    check_preserved_class_rows(c)
    check_dropped_column_data(c)
    check_required_tables(c)
    check_digital_signatures(c)
    check_identifier_class(c)
    check_views(c)
    check_facility_and_clinic(c)
    check_roles_and_assignments(c)
    check_expired_logins(c)
    check_login_names(c)
    check_prevention_types(c)
    check_appointment_statuses(c)
    check_rich_text_letter(c)
    check_removed_module_properties(c)
    check_indicator_templates(c)
    check_properties(c, properties, locked_notes)
    check_text_encoding(c)
    check_unknown_columns(c, schema_map)
    check_source_fingerprint(c, province)
    record_inventory(c)
    report_query_diagnostics(c)

    verdict, exit_code, acknowledged, outstanding = preflight_verdict(
        findings, accepted)

    return {
        "verdict": verdict,
        "exit_code": exit_code,
        "schema_map_version": SCHEMA_MAP_VERSION,
        "generated_at": datetime.datetime.now().isoformat(),
        "province": province,
        "accepted": sorted(accepted),
        "acknowledged": acknowledged,
        "required_accepts": sorted(set(
            f["accept"] for f in outstanding)),
        "findings": findings,
    }


def render_text(report):
    """The human-readable report: blockers first, then advisories, then
    info. The JSON report is the machine-readable twin."""
    lines = []
    lines.append("OSCAR 19 -> CARLOS migration preflight (experimental)  "
                 "[manifest {0}]".format(report["schema_map_version"]))
    lines.append("=" * 72)
    order = {BLOCKER: 0, ADVISORY: 1, INFO: 2}
    for f in sorted(report["findings"], key=lambda x: order[x["severity"]]):
        lines.append("")
        lines.append("[{0}] {1}".format(f["severity"].upper(), f["title"]))
        if f.get("detail"):
            lines.append("  " + f["detail"])
        if f.get("accept"):
            lines.append("  cleared by: --accept " + f["accept"])
        data = f.get("data")
        if isinstance(data, dict):
            for k in sorted(data):
                lines.append("    {0}: {1}".format(k, data[k]))
    lines.append("")
    lines.append("-" * 72)
    lines.append("VERDICT: " + report["verdict"])
    # A blocker with no --accept is cleared by correcting the source,
    # never by a flag. The flags printed alone under a no-go read as
    # "pass these and the import runs" to an operator who had one such
    # blocker left, so name those blockers first and offer the flags only
    # as what remains after them.
    uncleared = []
    for f in report["findings"]:
        if f["severity"] == BLOCKER and not f.get("accept"):
            uncleared.append(f["title"])
    flags = " ".join("--accept " + a for a in report["required_accepts"])
    if uncleared:
        lines.append("needs correction first — no --accept clears:")
        for title in sorted(set(uncleared), key=uncleared.index):
            repeats = uncleared.count(title)
            lines.append("  - " + title + (
                " ({0} findings)".format(repeats) if repeats > 1 else ""))
        if flags:
            lines.append("once corrected, also needs: " + flags)
    elif flags:
        lines.append("would proceed with: " + flags)
    if report["acknowledged"]:
        lines.append("acknowledged: " + ", ".join(report["acknowledged"]))
    # A `go` printed straight above the bundling recipe reads as a
    # green light. Some P4 refusals cannot be measured from the clinic
    # at all, and none of them has an --accept, so the honest report
    # repeats what it could not predict right where the operator decides
    # to ship.
    unmeasured = [f for f in report["findings"]
                  if f["id"] in UNMEASURED_FINDING_IDS]
    if unmeasured:
        lines.append("")
        lines.append("NOT MEASURED HERE — a 'go' is silent about these, "
                     "not a clearance of them:")
        for f in unmeasured:
            lines.append("  - " + f["title"])
        lines.append("  The target completes these checks before copying. "
                     "See the findings above for how to proceed.")
    lines.append("")
    lines.append("Next step on a 'go': bundle the three inputs on this "
                 "server and ship them to the CARLOS host:")
    lines.append("  # stop Tomcat FIRST: OSCAR 19 tables are usually "
                 "MyISAM, for which")
    lines.append("  # --single-transaction gives no consistency at all "
                 "against a live database")
    lines.append("  # Run as a Bash script in a private export directory; "
                 "stop on any failed command.")
    lines.append("  set -euo pipefail")
    lines.append("  umask 077")
    # the flags are built from THIS schema's views, so the operator
    # copies a command that works here rather than the generic one,
    # which would die at P1 on the first view's DEFINER clause
    views = [f for f in report["findings"] if f["id"] == VIEWS_FINDING]
    view_flags = ""
    if views:
        view_flags = " " + " ".join(ignore_table_flags(views[0]["data"]))
    lines.append("  # Copy /usr/share/carlos-emr/o19-manifest/export-medication-floats.py "
                 "from the matching CARLOS package into this private directory.")
    lines.append("  mysqldump --single-transaction --quick --skip-triggers "
                 "{0}<db> |".format(view_flags.strip() + " " if view_flags else ""))
    lines.append("    python3 export-medication-floats.py --complete-dump "
                 "--db <db> | gzip > o19.sql.gz.tmp")
    lines.append("  mv o19.sql.gz.tmp o19.sql.gz")
    lines.append("    (MySQL 5.6+: add --set-gtid-purged=OFF; the import "
                 "refuses a dump that sets GTID_PURGED)")
    if views:
        lines.append("    (the --ignore-table flags leave this schema's "
                     "view(s) out: mysqldump writes each")
        lines.append("     with a DEFINER the import's restore account "
                     "cannot set, and the import needs")
        lines.append("     none of them — it migrates base tables only)")
    lines.append("  tar -C /var/lib/OscarDocument -czf o19-documents.tar.gz "
                 "<context-dir>")
    lines.append("  # refresh this check with --digests "
                 "o19-digests.json while all source writers remain stopped;")
    lines.append("  # CARLOS host uses it to prove the transfer carried "
                 "every value")
    lines.append("  tar -czf - o19.sql.gz o19-documents.tar.gz "
                 "oscar.properties o19-digests.json \\")
    lines.append("    | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt "
                 "-pass file:PASSFILE \\")
    lines.append("    -out o19-bundle.tar.gz.enc")
    lines.append("    (OpenSSL 1.0.x, e.g. Ubuntu 14.04, has neither "
                 "-pbkdf2 nor -iter: use")
    lines.append("     `openssl enc -aes-256-cbc -md sha256 -salt` and tell "
                 "the CARLOS operator,")
    lines.append("     who then passes --bundle-openssl-opt -md "
                 "--bundle-openssl-opt sha256)")
    lines.append("  sha256sum o19-bundle.tar.gz.enc   # send the digest with "
                 "the "
                 "password, separately from the file")
    lines.append("Migration output must receive a technical review before "
                 "clinical use.")
    return "\n".join(lines) + "\n"


def write_private_json(path, report):
    """A machine-readable document at 0600 (the report, or the digests).

    This is the one tool in the set that runs on the SOURCE OSCAR 19
    server, as an ordinary user on a host the clinic still works on, so
    "root-only anyway" is not the excuse it is inside the import's own
    0700 workspace. The report's `data` carries the clinic's table
    names, role names, dashboard indicator names and property keys, and
    the digest document carries every table and column name in the
    schema; a plain `open()` would leave either one 0644 under the usual
    umask.

    `fchmod` after the open, not the `os.open` mode: that mode applies
    to a NEW file only, so re-running the assessment over an existing
    report would keep whatever mode it already had."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, sort_keys=True)


def main(argv=None):
    """Standalone entrypoint, run on the CLINIC's OSCAR 19 server before
    any bundle is built.

    Kept Python 3.4-compatible and dependency-free so it runs unchanged
    on an Ubuntu 14.04 host. Returns the verdict as the exit code: 0 go,
    1 go with acknowledgements, 2 no-go, 3 tool error."""
    ap = argparse.ArgumentParser(
        description="OSCAR 19 -> CARLOS migration feasibility check "
                    "(assessment mode; experimental)")
    ap.add_argument("--db", required=True, help="OSCAR database name")
    ap.add_argument("--mysql-cmd", default="mysql",
                    help="mysql/mariadb client command (default: mysql)")
    ap.add_argument("--mysql-arg", action="append", default=[],
                    metavar="ARG",
                    help="argument passed to the client (repeatable); use "
                         "the =form for values starting with '-', e.g. "
                         "--mysql-arg=-uroot --mysql-arg=--host=127.0.0.1")
    ap.add_argument("--mysql-password-file", metavar="PATH",
                    help="file holding the client password (handed over "
                         "as MYSQL_PWD, never on the command line); "
                         "alternatively use a client defaults file via "
                         "--mysql-arg=--defaults-extra-file=PATH")
    ap.add_argument("--properties", help="path to the deployed "
                    "oscar.properties (recommended)")
    ap.add_argument("--province", default="on", choices=["on", "bc"])
    ap.add_argument("--accept", action="append", default=[],
                    metavar="CLASS", choices=list(ACCEPT_IDS),
                    help="acknowledge a blocker class (repeatable): "
                    + ", ".join(ACCEPT_IDS))
    ap.add_argument("--json", metavar="PATH",
                    help="also write the machine-readable report here")
    ap.add_argument("--digests", metavar="PATH",
                    help="also write per-table content digests here, and "
                         "ship the file in the bundle: it is what lets "
                         "the CARLOS host prove the dump and restore "
                         "carried every VALUE, not merely the right "
                         "number of rows. Costs one full scan of the "
                         "database (~200k rows/s)")
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on a bad argument and 0 after --help; only the
        # latter is not a tool error, and 2 is a verdict code here
        return 0 if exc.code == 0 else EXIT_TOOL_ERROR

    if SCHEMA_MAP_VERSION == "unpopulated":
        print("ERROR: this copy of o19_preflight.py carries no generated "
              "manifest data;\nregenerate it with "
              "scripts/migration/o19/generate_manifests.py", file=sys.stderr)
        return EXIT_TOOL_ERROR

    props = None
    if args.properties:
        try:
            props = parse_properties(args.properties)
        except (IOError, OSError, ValueError) as exc:
            print("ERROR: cannot read --properties '{0}': {1}"
                  .format(args.properties, exc), file=sys.stderr)
            return EXIT_TOOL_ERROR

    bad = refused_client_arg_shape(args.mysql_arg)
    if bad:
        print("ERROR: client argument {0} refused: a bare -p would prompt "
              "on every query (each check runs a fresh client) and an "
              "attached password lands in the process list. Pass the "
              "password via --mysql-password-file PATH or "
              "--mysql-arg=--defaults-extra-file=PATH instead."
              .format(bad), file=sys.stderr)
        return EXIT_TOOL_ERROR
    env = None
    if args.mysql_password_file:
        import os
        try:
            with open(args.mysql_password_file, "rb") as fh:
                password = fh.read().decode("utf-8", "replace") \
                    .rstrip("\r\n")
        except (IOError, OSError) as exc:
            print("ERROR: cannot read --mysql-password-file '{0}': {1}"
                  .format(args.mysql_password_file, exc), file=sys.stderr)
            return EXIT_TOOL_ERROR
        env = dict(os.environ)
        env["MYSQL_PWD"] = password

    query = make_cli_query(args.mysql_cmd, args.mysql_arg, args.db, env=env)
    try:
        query("SELECT 1")
    except Exception as exc:
        print("ERROR: cannot query database '{0}': {1}"
              .format(args.db, exc), file=sys.stderr)
        return EXIT_TOOL_ERROR

    # anything that breaks from here on is a TOOL failure, reported as
    # such — never as a verdict exit code
    try:
        report = run_checks(query, properties=props,
                            province=args.province, accepted=args.accept)
        # the machine report first: a rendering problem must never cost it
        if args.json:
            write_private_json(args.json, report)
        if args.digests:
            # the one step here that scans every row; say so before it
            # starts, on stderr, so the report on stdout stays the
            # machine-readable-adjacent thing it is
            print("taking content digests (one full scan of '{0}')..."
                  .format(args.db), file=sys.stderr)
            schema_expr = "'{0}'".format(args.db)
            digests = collect_digests(
                query, schema_expr, base_table_names(query, schema_expr),
                province=args.province, db_name=args.db)
            write_private_json(args.digests, digests)
        text = render_text(report)
        # bytes, not str: a 2014-era Python under LANG=C would refuse any
        # non-ASCII character in a role or table name on the way out
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            sys.stdout.flush()
            buf.write(text.encode("utf-8"))
            buf.flush()
        else:
            sys.stdout.write(text)
        if args.json:
            print("json report written to " + args.json)
        if args.digests:
            print("content digests written to {0} ({1} table(s))".format(
                args.digests, len(digests["tables"])))
            # A table left out of `tables` is the fail-closed half of
            # collect_digests, and the operator is the only person who
            # can act on it while still AT the clinic. Buried in the
            # JSON it costs a second trip: at P2 the import reports the
            # table as unverified and demands --accept no-content-digests
            # or a re-run of the assessment. Most of these tables are
            # copy-class clinical or billing tables that no CHECK counts,
            # so the query-errors blocker never sees them and the verdict
            # stays a clean `go`. On stderr, beside the "taking content
            # digests" line, so the report on stdout is unchanged.
            errors = digests.get("errors") or {}
            if errors:
                print("WARNING: {0} table(s) could NOT be measured and "
                      "carry no digest; the import will report them as "
                      "unverified:".format(len(errors)), file=sys.stderr)
                for name in sorted(errors):
                    print("  {0}: {1}".format(name, errors[name]),
                          file=sys.stderr)
    except Exception as exc:
        print("ERROR: preflight could not complete: {0}".format(exc),
              file=sys.stderr)
        return EXIT_TOOL_ERROR
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
