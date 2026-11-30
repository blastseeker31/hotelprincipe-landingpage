// Hotel Príncipe — formulario de empleo (extraído de trabajo.html para CSP script-src 'self')
    (function() {
      'use strict';

      // ── Anti-spam: set page load timestamp ──
      document.getElementById('_load_time').value = Date.now() / 1000;

      // ── Anti-spam: fetch CSRF token ──
      fetch('/api/csrf')
        .then(function(r) { return r.json(); })
        .then(function(data) {
          document.getElementById('csrf_token').value = data.token;
        })
        .catch(function() {
          // Reintento único: sin token el servidor rechaza en silencio y el
          // usuario creería que su solicitud fue enviada.
          setTimeout(function() {
            fetch('/api/csrf').then(function(r) { return r.json(); })
              .then(function(data) {
                document.getElementById('csrf_token').value = data.token || '';
              }).catch(function() {});
          }, 1500);
        });

      var form = document.getElementById('trabajo-form');
      var submitBtn = document.getElementById('form-submit-btn');
      var toast = document.getElementById('toast');
      var toastTimer = null;
      var submitting = false;

      /* ── Toast ── */
      function showToast(message, type) {
        if (toastTimer) clearTimeout(toastTimer);
        toast.textContent = message;
        toast.className = 'trabajo-toast trabajo-toast-' + type + ' show';
        toastTimer = setTimeout(function() {
          toast.classList.remove('show');
        }, 6000);
      }

      /* ── Remove error highlights ── */
      function clearErrors() {
        var errored = form.querySelectorAll('.error');
        for (var i = 0; i < errored.length; i++) {
          errored[i].classList.remove('error');
        }
      }

      /* ── Highlight a field as error ── */
      function markError(el) {
        el.classList.add('error');
        el.addEventListener('input', function onInput() {
          el.classList.remove('error');
          el.removeEventListener('input', onInput);
        });
        el.addEventListener('change', function onChange() {
          el.classList.remove('error');
          el.removeEventListener('change', onChange);
        });
      }

      /* ── Conditional fields ── */
      function toggleConditional(triggerId, targetId) {
        var trigger = document.getElementById(triggerId);
        var target = document.getElementById(targetId);
        if (!trigger || !target) return;

        function update() {
          var show = trigger.value === 'si';
          var fields = target.querySelectorAll('input, textarea');
          if (show) {
            target.classList.add('visible');
          } else {
            target.classList.remove('visible');
            for (var i = 0; i < fields.length; i++) fields[i].value = '';
          }
          // El backend exige el detalle cuando el trigger es «sí»: marcarlo obligatorio
          // en UI para que la validación del navegador lo capture antes de enviar.
          for (var k = 0; k < fields.length; k++) fields[k].required = show;
        }
        trigger.addEventListener('change', update);
        update();
      }

      toggleConditional('exp_atencion', 'detalle-exp-atencion-wrap');
      toggleConditional('idiomas', 'detalle-idiomas-wrap');
      toggleConditional('exp_limpieza', 'detalle-exp-limpieza-wrap');

      /* ── Selector de puesto: muestra las secciones de la vacante elegida,
         oculta las demás y deshabilita sus campos (FormData y la validación
         de obligatorios ignoran los campos deshabilitados). ── */
      var puestoRadios = form.querySelectorAll('input[name="puesto"]');
      var puestoBlocks = form.querySelectorAll('.form-section-block[data-puesto]');

      function applyPuesto() {
        var checked = form.querySelector('input[name="puesto"]:checked');
        var puesto = checked ? checked.value : 'recepcion';
        var visibleNum = 0;
        for (var i = 0; i < puestoBlocks.length; i++) {
          var block = puestoBlocks[i];
          var forPuesto = block.getAttribute('data-puesto');
          var show = forPuesto === 'ambos' || forPuesto === puesto;
          if (show) {
            block.removeAttribute('hidden');
            visibleNum++;
            var num = block.querySelector('.form-section-num');
            if (num) num.textContent = 'Sección ' + visibleNum;
          } else {
            block.setAttribute('hidden', '');
          }
          var controls = block.querySelectorAll('input, select, textarea');
          for (var j = 0; j < controls.length; j++) controls[j].disabled = !show;
        }
      }
      for (var r = 0; r < puestoRadios.length; r++) {
        puestoRadios[r].addEventListener('change', applyPuesto);
      }
      applyPuesto();

      /* ── Phone auto-format: +504 prefix, auto-dash ── */
      var telefonoEl = document.getElementById('telefono');
      telefonoEl.addEventListener('input', function() {
        var raw = this.value.replace(/[^\d]/g, '');     // solo dígitos
        if (raw.length > 8) raw = raw.slice(0, 8);      // máx 8 dígitos
        if (raw.length > 4) {
          this.value = raw.slice(0, 4) + '-' + raw.slice(4);
        } else {
          this.value = raw;
        }
      });
      // Prevent non-numeric keys
      telefonoEl.addEventListener('keydown', function(e) {
        var allowed = ['Backspace','Delete','ArrowLeft','ArrowRight','Tab','-'];
        if (allowed.indexOf(e.key) !== -1) return;
        if (e.key < '0' || e.key > '9') e.preventDefault();
      });

      /* ── File upload display + PDF validation ── */
      var fileInput = document.getElementById('cv');
      var fileDisplay = document.getElementById('file-display');
      var fileWarning = document.getElementById('file-warning');
      var fileHint = fileDisplay.querySelector('.file-hint');

      fileInput.addEventListener('change', function() {
        var file = fileInput.files[0];
        fileWarning.classList.remove('visible');

        if (!file) {
          fileDisplay.classList.remove('has-file');
          fileHint.textContent = 'Seleccione su archivo PDF';
          return;
        }

        var isPDF = file.type === 'application/pdf' || file.name.toLowerCase().indexOf('.pdf') === file.name.length - 4;
        if (!isPDF) {
          fileWarning.classList.add('visible');
          fileInput.value = '';
          fileDisplay.classList.remove('has-file');
          fileHint.textContent = 'Seleccione su archivo PDF';
          markError(fileDisplay);
          return;
        }

        if (file.size > 5 * 1024 * 1024) {
          showToast('El archivo excede el tamaño máximo de 5 MB. Por favor seleccione un archivo más pequeño.', 'error');
          fileInput.value = '';
          fileDisplay.classList.remove('has-file');
          fileHint.textContent = 'Seleccione su archivo PDF';
          return;
        }

        fileDisplay.classList.add('has-file');
        var sizeMB = (file.size / (1024 * 1024)).toFixed(1);
        fileHint.innerHTML = '<span class="file-name">' + esc(file.name) + '</span><br><span class="file-hint">' + sizeMB + ' MB — Haga clic para cambiar</span>';
      });

      /* ── Form submission ── */
      form.addEventListener('submit', function(e) {
        e.preventDefault();

        if (submitting) return;
        clearErrors();

        // Validate all required fields
        var required = form.querySelectorAll('[required]');
        var firstError = null;

        for (var i = 0; i < required.length; i++) {
          var el = required[i];
          if (el.disabled) continue;

          if (el.type === 'file') {
            if (!el.files || el.files.length === 0) {
              markError(fileDisplay);
              if (!firstError) firstError = fileDisplay;
            }
          } else if (el.tagName === 'SELECT') {
            if (!el.value || el.value === '') {
              markError(el);
              if (!firstError) firstError = el;
            }
          } else {
            if (!el.value || el.value.trim() === '') {
              markError(el);
              if (!firstError) firstError = el;
            }
          }
        }

        if (firstError) {
          showToast('Por favor complete todos los campos obligatorios marcados con asterisco (*).', 'error');
          firstError.scrollIntoView({ behavior: 'smooth', block: 'center' });
          if (firstError.focus) firstError.focus();
          return;
        }

        // Email validation
        var emailEl = document.getElementById('email');
        var emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
        if (!emailRegex.test(emailEl.value.trim())) {
          showToast('Por favor ingrese un correo electrónico válido.', 'error');
          markError(emailEl);
          emailEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
          emailEl.focus();
          return;
        }

        // Age validation
        var edadEl = document.getElementById('edad');
        var edad = parseInt(edadEl.value, 10);
        if (isNaN(edad) || edad < 18 || edad > 99) {
          showToast('Por favor ingrese una edad válida entre 18 y 99 años.', 'error');
          markError(edadEl);
          edadEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
          edadEl.focus();
          return;
        }

        // Phone validation: must be +504 XXXX-XXXX (8 digits)
        var phoneRegex = /^\d{4}-\d{4}$/;
        if (!phoneRegex.test(telefonoEl.value)) {
          showToast('El número de teléfono debe tener 8 dígitos en formato +504 XXXX-XXXX.', 'error');
          markError(telefonoEl);
          telefonoEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
          telefonoEl.focus();
          return;
        }

        // PDF validation on submit
        var cvFile = fileInput.files[0];
        if (cvFile) {
          var isPDF = cvFile.type === 'application/pdf' || cvFile.name.toLowerCase().indexOf('.pdf') === cvFile.name.length - 4;
          if (!isPDF) {
            showToast('Solamente se admiten archivos en formato PDF.', 'error');
            markError(fileDisplay);
            fileDisplay.scrollIntoView({ behavior: 'smooth', block: 'center' });
            return;
          }
          if (cvFile.size > 5 * 1024 * 1024) {
            showToast('El archivo excede el tamaño máximo de 5 MB.', 'error');
            markError(fileDisplay);
            fileDisplay.scrollIntoView({ behavior: 'smooth', block: 'center' });
            return;
          }
        }

        // Sin token CSRF el servidor rechaza en silencio: avisar y no enviar.
        if (!document.getElementById('csrf_token').value) {
          showToast('No se pudo cargar el formulario de forma segura. Recargue la página e intente de nuevo.', 'error');
          return;
        }

        // Loading state
        submitting = true;
        var originalText = submitBtn.textContent;
        submitBtn.textContent = 'Enviando solicitud…';
        submitBtn.disabled = true;
        submitBtn.classList.add('loading');

        var formData = new FormData(form);

        fetch(form.action, {
          method: 'POST',
          body: formData
        })
        .then(function(response) {
          if (!response.ok) {
            return response.json().then(function(data) {
              var e = new Error(data.error || 'Error del servidor');
              e.serverMessage = data.error || '';
              throw e;
            });
          }
          return response.json();
        })
        .then(function(result) {
          if (result && result.ok) {
            showToast('Su solicitud ha sido recibida exitosamente. Nos comunicaremos con usted si su perfil es seleccionado. ¡Gracias por su interés en Hotel Príncipe!', 'success');
            form.reset();
            fileDisplay.classList.remove('has-file');
            fileHint.textContent = 'Seleccione su archivo PDF';
            var condFields = document.querySelectorAll('.conditional-field');
            for (var i = 0; i < condFields.length; i++) {
              condFields[i].classList.remove('visible');
            }
            applyPuesto();
            clearErrors();
            window.scrollTo({ top: 0, behavior: 'smooth' });
          } else {
            throw new Error(result ? (result.error || 'Error del servidor') : 'Error del servidor');
          }
        })
        .catch(function(err) {
          showToast(err && err.serverMessage ? err.serverMessage : 'Lamentamos el inconveniente. No se pudo procesar su solicitud en este momento. Por favor intente nuevamente o comuníquese al +504 2443-0516.', 'error');
          console.error('Submit error:', err);
        })
        .finally(function() {
          submitBtn.textContent = originalText;
          submitBtn.disabled = false;
          submitBtn.classList.remove('loading');
          submitting = false;
        });
      });

      /* ── esc() HTML-escape utility ── */
      function esc(str) {
        if (str == null) return '';
        return String(str)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;')
          .replace(/'/g, '&#39;');
      }
    })();
