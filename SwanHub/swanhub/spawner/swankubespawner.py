import asyncio
import ssl
from math import ceil

from jupyterhub.traitlets import ByteSpecification
from kubernetes_asyncio.client.rest import ApiException
from kubernetes_asyncio.config.incluster_config import SERVICE_CERT_FILENAME
from kubespawner import KubeSpawner
from traitlets import Dict, Float

from ._gpuinfo import AvailableGPUs
from .swanspawner import define_SwanSpawner_from

# Python >= 3.13 adds ssl.VERIFY_X509_STRICT which rejects the old Kubernetes
# API server certificate. We remove that strict check but only for in-cluster
# The Hub also uses a connection to the API for getting available GPUs so
# this must be run before that
# TEMPORARY: Recently created clusters already have the Authority Key
# Identifier extension, so we can soon 'openstack coe ca rotate', or
# recreate the cluster (and update everyone and Argo's kubeconfigs)

_load_verify_locations = ssl.SSLContext.load_verify_locations


def _load_verify_locations_relaxed(self, cafile=None, *args, **kwargs):
    if cafile == SERVICE_CERT_FILENAME:
        self.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return _load_verify_locations(self, cafile, *args, **kwargs)


ssl.SSLContext.load_verify_locations = _load_verify_locations_relaxed


class SwanKubeSpawner(define_SwanSpawner_from(KubeSpawner)):
    mem_request_fraction = Float(
        default_value=0.5,
        config=True,
        help="Fraction of the memory value selected by the user that will be requested",
    )

    high_mem_threshold = ByteSpecification(
        None,
        config=True,
        help="From this memory and above, non-GPU sessions land on nodes with labels in high_mem_node_selector",
    )

    high_mem_node_selector = Dict(
        config=True,
        help="Node lables required by sessions with high_mem_threshold",
    )

    accpy = Dict(
        config=True,
        help="URL of the Acc-Py user image.",
    )

    # Constant that sets a role name for participants of SWAN events
    SWAN_EVENTS_ROLE = "swan-events"
    LHCB_SWAN_ROLE = "lhcb-swan-users"

    gpus = AvailableGPUs(SWAN_EVENTS_ROLE, LHCB_SWAN_ROLE)

    async def start(self):
        """Perform extra configurations required for SWAN session spawning in
        kubernetes.
        """
        # CPU limit is set to what the user selects in the form
        # The request (guarantee) is statically set in the chart;
        # the resulting overcommit is acceptable since users stay idle
        # most of the time
        self.cpu_limit = self.user_options[self.user_n_cores]

        # Memory limit is set to what the user selects in the form
        # The request (guarantee) is a fraction of the above
        self.mem_limit = self.user_options[self.user_memory]
        self.mem_guarantee = ceil(self.mem_limit * self.mem_request_fraction)

        # If the user selected an Acc-Py based custom environment,
        # use the corresponding image.
        if (
            self.user_options[self.software_source] == self.customenv_special_type
            and self.user_options.get(self.builder) == "accpy"
        ):
            if "image" not in self.accpy:
                raise RuntimeError("The user selected an Acc-Py environment, but no Acc-Py image was configured")
            self.image = f"{self.accpy['image']['name']}:{self.accpy['image']['tag']}"

        try:
            # start configured container
            startup = await super().start()

            return startup
        except BaseException as e:
            self.log.error("Error while spawning the user container: %s", e, exc_info=True)
            raise e

    async def _get_pod_events_and_logs(self, *, tail_lines=1000):
        """Retrieve pod events and logs for the notebook container"""
        events = "\n".join(f"{e['lastTimestamp'] or e['eventTime']} {e['reason']}: {e['message']}" for e in self.events)
        try:
            # use a timeout as this must not prevent actually stopping the pod
            logs = await asyncio.wait_for(
                self.api.read_namespaced_pod_log(
                    self.pod_name,
                    self.namespace,
                    container="notebook",
                    tail_lines=tail_lines,
                    timestamps=True,
                ),
                self.k8s_api_request_timeout,
            )
        except ApiException as e:
            logs = f"<error retrieving logs: {e}>"
        except TimeoutError:
            logs = "<timeout while retrieving logs>"
        return f"=== {self.pod_name} pod events ===\n{events}\n\n=== notebook container logs ===\n{logs}"

    async def stop(self, now=False):
        """Do custom cleanup after terminating user pod"""
        if self._spawn_future and not self._spawn_future.done():
            # Failed spawn: retrieve pod logs before the pod is deleted
            try:
                self.spawn_failure_logs = await self._get_pod_events_and_logs()
            except Exception:
                self.log.exception("Failed to collect spawn failure logs")
        try:
            # Log why the pod was stopped (e.g. evicted for exceeding its ephemeral-storage limit)
            pod = self.pod_reflector.pods.get(f"{self.namespace}/{self.pod_name}") if self.pod_reflector else None
            status = pod["status"] if pod else {}
            if status.get("reason"):
                self.log.warning(f"Pod {self.pod_name} stopped by K8s: {status['reason']}: {status.get('message', '')}")
            await super().stop()
        finally:
            username = self.user.name
            namespace = self.namespace

            # Delete Kubernetes secret storing EOS kerberos ticket of the user
            # Only needed when EOS is enabled (== local_home is False)
            if not self.local_home:
                eos_secret_name = f"eos-tokens-{username}"
                self.log.info(f"Deleting secret {namespace}:{eos_secret_name}")
                try:
                    await self.api.delete_namespaced_secret(eos_secret_name, namespace)
                except ApiException:
                    self.log.error(f"Error deleting secret {namespace}:{eos_secret_name}")

            # Cleanup for computing integrations (Spark, HTCondor)
            clean_spark = self.user_options.get(self.spark_cluster_field, "none") != "none"
            clean_condor = self.user_options.get(self.condor_pool, "none") != "none"
            if clean_spark or clean_condor:
                # Delete NodePort service opening ports for computing integrations
                computing_ports_service = f"computing-ports-{username}"
                self.log.info(f"Deleting service {namespace}:{computing_ports_service}")
                try:
                    await self.api.delete_namespaced_service(computing_ports_service, namespace)
                except ApiException as e:
                    self.log.error(f"Error deleting service {namespace}:{computing_ports_service}: {e}")

                if clean_spark:
                    # Delete Kubernetes secret with Hadoop delegation tokens
                    hadoop_secret_name = f"hadoop-tokens-{username}"
                    self.log.info(f"Deleting secret {namespace}:{hadoop_secret_name}")
                    try:
                        await self.api.delete_namespaced_secret(hadoop_secret_name, namespace)
                    except ApiException as e:
                        self.log.error(f"Error deleting secret {namespace}:{hadoop_secret_name}: {e}")

            # free GPU update
            gpu_flavour = self.user_options.get("gpu")
            if gpu_flavour and gpu_flavour.lower() != "none":
                try:
                    self.gpus._update_free_gpu_flavours()
                    self.log.info(f"Update free GPU count for {gpu_flavour} after user stop.")
                except Exception as e:
                    self.log.error(f"Failed to update free GPU count: {e}")

    async def _get_user_roles(self, spawner):
        """Fetch user roles from auth state"""
        try:
            auth_state = await spawner.user.get_auth_state()
            user_roles = set(auth_state.get("roles", []))
        except Exception as e:
            self.log.error("Failed to retrieve user roles from auth_state: %s", e, exc_info=True)
            user_roles = set()
        return user_roles

    async def _render_templated_options_form(self, spawner):
        """
        Adds dynamic GPU information to render as part of the options form
        """
        # Determine user type based on roles
        user_roles = await self._get_user_roles(spawner)
        gpu_flavours = self.gpus.get_available_gpu_flavours(user_roles)
        free_gpu_flavours = self.gpus.get_free_gpu_flavours(user_roles)

        # Sort flavours by count so the most common one appears first in the list,
        # and therefore is rendered first in the form.
        self._dynamic_form_info["gpu_flavours"] = list(gpu_flavours.keys())
        self._dynamic_form_info["free_gpu_flavours"] = sorted(
            free_gpu_flavours, key=lambda x: free_gpu_flavours[x].free, reverse=True
        )
        return super()._render_templated_options_form(spawner)
