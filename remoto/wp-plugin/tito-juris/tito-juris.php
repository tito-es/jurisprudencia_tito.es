<?php
/**
 * Plugin Name: Tito Juris – conector personal
 * Description: Emite y muestra la clave personal del conector MCP de jurisprudencia a los usuarios registrados. Shortcode: [tito_juris_cuenta]
 * Version: 0.1.0
 * Requires PHP: 7.4
 *
 * CONFIGURACIÓN (wp-config.php, nunca en la base de datos ni en el repositorio):
 *   define('TITO_JURIS_URL',    'https://mcp.tito.es');          // base del servidor remoto, sin barra final
 *   define('TITO_JURIS_SECRET', '…el mismo valor que TITO_ADMIN_SECRET del servidor…');
 *
 * La clave se crea la primera vez que el usuario abre la página «Mi cuenta» (no en el registro), así un registro no falla si el servidor
 * está caído y no se emiten claves para cuentas que nunca entran. La clave se guarda en el meta del usuario para poder mostrarla.
 */
if (!defined('ABSPATH')) {
    exit;
}

const TITO_JURIS_META = 'tito_juris_clave';

function tito_juris_configurado(): bool {
    return defined('TITO_JURIS_URL') && defined('TITO_JURIS_SECRET') && strlen((string) TITO_JURIS_SECRET) >= 24;
}

/** Llama al servidor remoto. Devuelve el array JSON o WP_Error. */
function tito_juris_api(string $metodo, string $ruta, array $datos) {
    $url  = rtrim((string) TITO_JURIS_URL, '/') . $ruta;
    $args = array(
        'timeout' => 15,
        'headers' => array('X-Admin-Secret' => (string) TITO_JURIS_SECRET, 'Content-Type' => 'application/json'),
    );
    if ($metodo === 'POST') {
        $args['body'] = wp_json_encode($datos);
        $resp = wp_remote_post($url, $args);
    } else {
        $resp = wp_remote_get(add_query_arg($datos, $url), $args);
    }
    if (is_wp_error($resp)) {
        return $resp;
    }
    $codigo = (int) wp_remote_retrieve_response_code($resp);
    $json   = json_decode(wp_remote_retrieve_body($resp), true);
    if ($codigo !== 200 || !is_array($json)) {
        return new WP_Error('tito_juris', 'El servidor del conector respondió ' . $codigo);
    }
    return $json;
}

/** Devuelve la clave del usuario; la crea si no tiene. $regenerar=true revoca la anterior y emite otra. */
function tito_juris_clave(int $uid, bool $regenerar = false) {
    $actual = (string) get_user_meta($uid, TITO_JURIS_META, true);
    if ($actual !== '' && !$regenerar) {
        return $actual;
    }
    $r = tito_juris_api('POST', '/admin/clave', array('wp_user_id' => $uid));
    if (is_wp_error($r) || empty($r['clave'])) {
        return is_wp_error($r) ? $r : new WP_Error('tito_juris', 'Respuesta sin clave');
    }
    update_user_meta($uid, TITO_JURIS_META, $r['clave']);
    return $r['clave'];
}

function tito_juris_shortcode(): string {
    if (!is_user_logged_in()) {
        return '<p>Para obtener tu conector necesitas una cuenta gratuita. <a href="' . esc_url(wp_registration_url()) . '">Regístrate</a> o <a href="'
            . esc_url(wp_login_url(get_permalink())) . '">inicia sesión</a>.</p>';
    }
    if (!tito_juris_configurado()) {
        return '<p>El conector aún no está configurado. Vuelve a intentarlo más tarde.</p>';
    }
    $uid = get_current_user_id();
    $aviso = '';
    if (isset($_POST['tito_juris_regenerar'])) {
        if (!isset($_POST['_wpnonce']) || !wp_verify_nonce(sanitize_text_field(wp_unslash($_POST['_wpnonce'])), 'tito_juris_regenerar')) {
            $aviso = '<p><strong>La sesión caducó. Recarga la página e inténtalo de nuevo.</strong></p>';
        } else {
            $nueva = tito_juris_clave($uid, true);
            $aviso = is_wp_error($nueva)
                ? '<p><strong>No se pudo regenerar la clave ahora mismo.</strong> Inténtalo de nuevo en unos minutos.</p>'
                : '<p><strong>Clave regenerada.</strong> La anterior ya no funciona: actualiza el conector en Claude con la URL nueva.</p>';
        }
    }
    $clave = tito_juris_clave($uid);
    if (is_wp_error($clave)) {
        return $aviso . '<p>No se pudo preparar tu conector ahora mismo. Inténtalo de nuevo en unos minutos.</p>';
    }
    $conector = rtrim((string) TITO_JURIS_URL, '/') . '/k/' . rawurlencode($clave) . '/mcp';
    $uso = tito_juris_api('GET', '/admin/uso', array('wp_user_id' => $uid));
    $usoTxt = (!is_wp_error($uso) && isset($uso['hoy'])) ? sprintf('Consultas hoy: %d · últimos 7 días: %d', (int) $uso['hoy'], (int) ($uso['ultimos_7_dias'] ?? 0)) : '';

    ob_start();
    echo $aviso; // ya escapado arriba
    ?>
    <div class="tito-juris">
        <h3>Tu conector personal</h3>
        <p>Es una dirección privada: no la compartas. Cualquiera que la tenga usaría tu cuenta.</p>
        <p><input type="text" id="tito-juris-url" value="<?php echo esc_attr($conector); ?>" readonly style="width:100%;font-family:monospace">
           <button type="button" onclick="var i=document.getElementById('tito-juris-url');i.select();navigator.clipboard&&navigator.clipboard.writeText(i.value);this.textContent='Copiado';">Copiar</button></p>
        <h4>Cómo instalarlo en Claude</h4>
        <ol>
            <li>Abre Claude (claude.ai o la aplicación de escritorio) → <em>Ajustes</em> → <em>Conectores</em>.</li>
            <li>Pulsa <em>Añadir conector personalizado</em>.</li>
            <li>Pon el nombre que quieras (por ejemplo «Jurisprudencia tito.es») y pega la dirección de arriba.</li>
            <li>Actívalo en tus conversaciones y pregunta, por ejemplo: «Dame el texto vigente del art. 1.6 del Código Civil».</li>
        </ol>
        <p><small>El plan de Claude puede limitar los conectores personalizados. Este servicio no incluye la jurisprudencia del CENDOJ ni el Tribunal Constitucional.</small></p>
        <?php if ($usoTxt !== '') : ?><p><small><?php echo esc_html($usoTxt); ?></small></p><?php endif; ?>
        <form method="post" onsubmit="return confirm('La clave actual dejará de funcionar. ¿Regenerar?');">
            <?php wp_nonce_field('tito_juris_regenerar'); ?>
            <button type="submit" name="tito_juris_regenerar" value="1">Regenerar clave</button>
        </form>
    </div>
    <?php
    return (string) ob_get_clean();
}
add_shortcode('tito_juris_cuenta', 'tito_juris_shortcode');

// La página con el shortcode es personal: que no la guarde ninguna caché compartida.
add_action('template_redirect', function () {
    global $post;
    if ($post instanceof WP_Post && has_shortcode($post->post_content, 'tito_juris_cuenta')) {
        if (!defined('DONOTCACHEPAGE')) {
            define('DONOTCACHEPAGE', true);
        }
        nocache_headers();
    }
});

// Si se borra el usuario, se revoca su clave (si el servidor no responde, la clave queda y se puede revocar a mano).
add_action('delete_user', function ($uid) {
    if (tito_juris_configurado() && get_user_meta((int) $uid, TITO_JURIS_META, true)) {
        tito_juris_api('POST', '/admin/revocar', array('wp_user_id' => (int) $uid));
    }
});
